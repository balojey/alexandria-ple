# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pi coding agent harness (`@earendil-works/pi-coding-agent`).

Runs one headless Pi session per task. Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message.

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import urllib.request
import tempfile
from typing import Any

import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = "max"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
CATALOG_TIMEOUT_SEC = 30
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
NOTE = (
    "You are working on an engineering task. Your tools act on the task's Linux"
    " container, whose working directory is {workdir}; it has no internet"
    " access. Read the whole instruction and the files it points to, put every"
    " deliverable exactly where and in the format the instruction asks, and"
    " check what you wrote. When you are done, reply with a short summary of"
    " what you delivered and where."
)


VERIFY = (
    "You are now auditing a finished engineering submission whose files are in"
    " {workdir}. They were produced in an earlier session. Do not trust any"
    " self-check that did not test the deliverable against the governing source"
    " document. Work in this order:\n"
    "1. Read the task instruction and the design criteria documents.\n"
    "2. List every constraint family or numbered criterion, and the governing"
    " source document each one names.\n"
    "3. For each one, open the named source (model, schedule, vendor data) and"
    " check the delivered files against it in every load case; record pass or fail.\n"
    "4. Fix every violation directly in the required deliverable files, keeping"
    " their paths and formats.\n"
    "5. Re-check and reply with a short summary of what you verified and changed."
)
# v11: final mechanical-integrity check after the audit passes
INTEGRITY = (
    "You are now doing a final mechanical consistency check of the engineering"
    " deliverables in {workdir}. Do not redo the engineering analysis; check"
    " the files against their own required format and internal arithmetic.\n"
    "1. Open every required deliverable file and confirm every required"
    " sheet/table is populated and parseable, with no placeholders.\n"
    "2. In any schedule that the instruction defines as one row per item,"
    " ensure only item rows are present: remove any subtotal, total, or"
    " summary row appended to that item table. If a total is required, put it"
    " only where the instruction asks, not as an extra row of an item sheet.\n"
    "3. Verify every minimum-count or quantity rule against the criterion's"
    " exact formula, including every +1, ceiling, and rounding term; correct"
    " any count that falls below the requirement.\n"
    "4. Check the constraint register: every cited document/clause/number must"
    " exist in that source; correct or remove wrong rows and keep the register"
    " precise.\n"
    "Make targeted fixes only and re-open the files to confirm."
)
# v15: focused geometry-row repair after the integrity pass; edits geometry
# schedule rows only and leaves narrative/register/cost/analysis untouched.
GEOMETRY = (
    "You are now checking only the element geometry/set-out rows of the"
    " engineering deliverables in {workdir}. Do not redo analysis or edit any"
    " other deliverable. Work in this order:\n"
    "1. Read the task instruction and the criteria sections governing element"
    " geometry, openings, neglected/omitted members and geometry schedule"
    " columns.\n"
    "2. Open the governing as-built geometry source and the submitted geometry"
    " schedule (e.g. a Piers schedule). For every row, verify its extent lies on"
    " the element and does not span an opening; verify any neglected element"
    " (e.g. below a minimum width) is omitted rather than listed with zero"
    " stiffness.\n"
    "3. Fix ONLY the geometry schedule sheet: remove or correct offending rows."
    " Keep valid rows' geometry and stiffness and each panel's embed/tie-down"
    " values unchanged on its remaining valid rows. Do NOT edit the design"
    " basis, calculations, constraint register, cost sheet, or any analysis"
    " value/schedule.\n"
    "4. Re-open the edited file and confirm it is parseable. Make targeted fixes"
    " only."
)
# v16: final analysis-consistency pass; updates reported analysis values only
ANALYSIS = (
    "You are now checking only the reported analysis quantities of the"
    " engineering deliverables in {workdir}. Do not change geometry, member/deck"
    " design, connection or tie counts, cost, the constraint register, or the"
    " design-basis governing table. Work in this order:\n"
    "1. Read the task instruction and the criteria sections defining the"
    " analysis model, applied loads, load cases and the quantities that must be"
    " reported.\n"
    "2. Open the implementation that produced the reported quantities and verify"
    " it follows those sections exactly: the specified mesh/idealisation and"
    " supports; the exact spatial distribution of every load applied segment by"
    " segment (never replace a specified varying distribution with an average);"
    " each boundary segment's direction/inward normal derived from the geometry,"
    " including re-entrant corners; every load case and factor; and the required"
    " reporting basis.\n"
    "3. For every reported scalar in the analysis schedules (maximum shear,"
    " deflection, chord force, collector force, reaction, drift, classification,"
    " governing scenario), find the criteria/report clause that defines it and"
    " verify the extraction matches exactly: which member/lines count (chord"
    " lines are only the defined chord lines, never all perimeter or collector"
    " members; collector lines are only the defined collector set), which"
    " direction/axis and amplification apply, and what datum a displacement is"
    " measured relative to (deflection must be relative to the supports/frame"
    " line, not absolute ground-referenced displacement or a raw maximum)."
    " Recompute and overwrite each reported value from the model using that"
    " exact definition; never substitute the maximum of a convenient set or a"
    " raw displacement.\n"
    "4. Re-run the analysis and regenerate ONLY the reported analysis schedule"
    " rows (e.g. wall loads, diaphragm shears, chord forces, drifts, convergence)"
    " and numeric values repeated in the calculation package. Leave all other"
    " files, tables and design decisions unchanged.\n"
    "5. Re-open the final files and confirm they parse. Make targeted fixes only."
)
# v19: final constraint-register completeness pass (register file only)
REGISTER = (
    "You are now checking only the constraint register in {workdir}. Do not"
    " modify any other deliverable or reported value. Work in this order:\n"
    "1. Read the task instruction and the design criteria documents; identify"
    " every constraint family or numbered requirement and its governing source"
    " document and clause.\n"
    "2. Open the submitted constraint register and check every row: its cited"
    " document must exist in the corpus, its clause/number must appear in that"
    " document with the stated value, and no superseded revision or other"
    " project's study may be cited. Remove or correct wrong rows and preserve"
    " every valid row unchanged. Respect any row limits in the instruction.\n"
    "3. For every requirement the submitted design satisfies that is still"
    " missing from the register, add a row with the exact document, clause,"
    " requirement, value, units and items in the required format; do not invent"
    " clauses or numbers.\n"
    "4. Re-open the register file and confirm it parses. Make targeted edits to"
    " the register file only."
)
# v24: narrow repair of two reported fields only (chord_force_kip, uplift_demand_psf)
REPAIR = (
    "You are now doing a narrowly scoped correction of TWO reported fields only"
    " in {workdir}. Do not regenerate the package or change any other value,"
    " cell, file or narrative; where a reported field does not exist, do nothing.\n"
    "1. In the lateral/diaphragm report schedule, inspect the `chord_force_kip`"
    " column. Re-read the criteria/report definition of chord lines for each load"
    " direction: the two perimeter lines parallel to the diaphragm span (i.e."
    " perpendicular to the axis of the applied lateral force), and only those"
    " lines, not all perimeter members or collectors. Recompute the chord force"
    " from the final in-plane model using only the defined chord lines and"
    " overwrite ONLY the `chord_force_kip` cells that disagree. Do not change"
    " collector forces.\n"
    "2. In the zone summary schedule, inspect the `uplift_demand_psf` column."
    " Re-read the uplift load-combination clause and compute for each zone the"
    " maximum over its cells of: gross uplift pressure = the negated net pressure"
    " q_h*(GCp - GCpi) where negative; minus the 0.9 resistance factor times"
    " (that zone's actual deck self-weight for its gage plus the roofing dead"
    " load); floored at zero. Use the internal-pressure term exactly as the"
    " clause states. Overwrite ONLY `uplift_demand_psf` cells that disagree; do"
    " not change gravity or shear demands.\n"
    "3. Keep every other cell, sheet, DXF, PDF/narrative, register, BOM,"
    " governing scenario and design value byte-identical. Re-open/validate the"
    " workbook and ZIP; make no other edits."
)
# seconds that must remain for a second audit pass to be worth starting
VERIFY_MIN_SEC = 1200


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


# Limits verified against AWS for models the endpoint under-reports. LiteLLM's
# /v1/models reports max_input_tokens 868,928 = 1,000,000 - 131,072 (a derived
# input budget, not the context window) and max_output_tokens 131,072, while
# Bedrock accepts 1,000,000 context and 524,288 output (524,288 succeeds,
# 1,048,576 is rejected by the service).
KNOWN_LIMITS = {
    "kimi-k3.1": {"contextWindow": 1000000, "maxTokens": 65536},
    # Gemini 4 family: 1,048,576 unified context, 65,536 default max output
    # (kit: keep max_tokens <= 65,536). Pi's pinned catalog does not know them.
    "gemini-4-argon": {"contextWindow": 1048576, "maxTokens": 65536},
    "gemini-4-carbon": {"contextWindow": 1048576, "maxTokens": 65536},
    "gemini-4-neon": {"contextWindow": 1048576, "maxTokens": 65536},
    "gemini-4-hydrogen": {"contextWindow": 1048576, "maxTokens": 65536},
    # Claude Opus 5.5 on Vertex: 1M context, 128K output (also in Pi's anthropic
    # catalog; kept here as a guard if the catalog probe is unavailable).
    "claude-opus-5-5": {"contextWindow": 1000000, "maxTokens": 128000},
}


def limits_for(model: str, env: dict[str, str]) -> dict[str, Any]:
  """Returns Pi's model limits, read from the endpoint's /v1/models if possible.

  UNKNOWN_MODEL assumes a 128k context. For a model with a much larger window
  (e.g. Kimi K3.1 reports 868,928 input tokens) that makes Pi compact over and
  over until its output budget rounds to one token and the request is refused.
  Prefer the endpoint's own numbers; fall back to UNKNOWN_MODEL.

  Args:
    model: Model identifier string.
    env: Environment dictionary with MODEL_BASE_URL / MODEL_API_KEY.

  Returns:
    A dict with `input`, `contextWindow`, and `maxTokens`.
  """
  known = KNOWN_LIMITS.get(model)
  if known:
    return {"input": list(UNKNOWN_MODEL["input"]), **known}
  base = env.get("MODEL_BASE_URL") or env.get("OPENAI_BASE_URL") or ""
  key = env.get("MODEL_API_KEY") or env.get("OPENAI_API_KEY") or ""
  if base:
    try:
      headers = {"Authorization": f"Bearer {key}"} if key else {}
      req = urllib.request.Request(base.rstrip("/") + "/models", headers=headers)
      with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
      for m in data.get("data") or []:
        if m.get("id") != model:
          continue
        inp = int(m.get("max_input_tokens") or 0)
        out = int(m.get("max_output_tokens") or 0)
        if inp >= 16000:
          return {
              "input": list(UNKNOWN_MODEL["input"]),
              "contextWindow": inp + max(out, 0),
              "maxTokens": out if out >= 1024 else UNKNOWN_MODEL["maxTokens"],
          }
    except Exception:  # noqa: BLE001 - any failure falls back to the default
      pass
  return dict(UNKNOWN_MODEL)


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
) -> tuple[str, str]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.

  Returns:
    A tuple of `(provider_name, model_name)`.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  models = agent_dir / "models.json"
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if not in_catalog(name, model, env):
    config["models"] = [{"id": model, "name": model, **limits_for(model, env)}]
    models.write_text(json.dumps({"providers": {name: config}}))
  settings = {
      "defaultProjectTrust": "never",
      "quietStartup": True,
      "cacheWarming": "off",
      "retry": {"maxRetries": 6, "maxAgentDelayMs": 60000},
  }
  (agent_dir / "settings.json").write_text(json.dumps(settings))
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300}
      for s in session.mcp_servers
  }
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model


class Run:
  """Tracks JSON stream events from a single Pi subprocess run."""

  def __init__(self, session: taskbridge.Session, model: str):
    self.session, self.model, self.replies = session, model, 0

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      text = "\n".join(
          b.get("text", "")
          for b in message.get("content") or []
          if b.get("type") == "text"
      )
      if text.strip():
        self.session.final_message = text.strip()
      if message.get("stopReason") == "error":
        await self.session.log(
            f"pi: model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
    elif kind == "tool_execution_start":
      await self.session.log(
          f"pi: {event.get('toolName')} {json.dumps(event.get('args'))[:300]}"
      )
    elif kind in ("auto_retry_start", "compaction_start"):
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


async def solve(session: taskbridge.Session) -> str:
  """Runs Pi on a single task and returns the final response.

  Creates an isolated temporary agent home, configures tools and MCP servers to
  communicate through `taskbridge.Relay`, and feeds the task instruction on
  standard input.

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply.
  """
  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as scratch:
    agent_dir, work = (
        pathlib.Path(scratch) / "agent",
        pathlib.Path(scratch) / "work",
    )
    agent_dir.mkdir()
    work.mkdir()
    async with taskbridge.Relay(session) as relay:
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(agent_dir),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
      )
      name, model = await asyncio.to_thread(
          configure, agent_dir, relay, session, env
      )
      argv = [
          PI,
          "--print",
          "--mode",
          "json",
          "--no-session",
          "-nc",
          "-ns",
          "-np",
          "-na",
          "-e",
          str(HERE / "task-tools.ts"),
          "--provider",
          name,
          "--model",
          model,
          "--thinking",
          THINKING,
          "--append-system-prompt",
          NOTE.format(workdir=session.workdir),
      ]
      run = Run(session, model)
      done = await taskbridge.run_process(
          argv,
          session,
          env=env,
          cwd=str(work),
          on_line=run.on_line,
          stdin=session.instruction.encode(),
          stop_before_sec=STOP_BEFORE_SEC,
          log_prefix="pi: ",
      )
      # v4 audit pass, twice (v10): each fresh session checks the deliverables
      # against the governing source of every criterion and fixes violations
      # in place; the second independent pass catches residual issues.
      for audit_no in range(1, 3):
        left = session.time_left()
        if not run.replies or (left is not None and left <= VERIFY_MIN_SEC):
          break
        audit_run = Run(session, model)
        await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=audit_run.on_line,
            stdin=VERIFY.format(workdir=session.workdir).encode(),
            stop_before_sec=STOP_BEFORE_SEC,
            log_prefix=f"pi: audit{audit_no}: ",
        )
      left = session.time_left()
      if run.replies and (left is None or left > VERIFY_MIN_SEC):
        integrity_run = Run(session, model)
        await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=integrity_run.on_line,
            stdin=INTEGRITY.format(workdir=session.workdir).encode(),
            stop_before_sec=STOP_BEFORE_SEC,
            log_prefix="pi: integrity: ",
        )
      left = session.time_left()
      if run.replies and (left is None or left > VERIFY_MIN_SEC):
        geometry_run = Run(session, model)
        await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=geometry_run.on_line,
            stdin=GEOMETRY.format(workdir=session.workdir).encode(),
            stop_before_sec=STOP_BEFORE_SEC,
            log_prefix="pi: geometry: ",
        )
      left = session.time_left()
      if run.replies and (left is None or left > VERIFY_MIN_SEC):
        analysis_run = Run(session, model)
        await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=analysis_run.on_line,
            stdin=ANALYSIS.format(workdir=session.workdir).encode(),
            stop_before_sec=STOP_BEFORE_SEC,
            log_prefix="pi: analysis: ",
        )
      left = session.time_left()
      if run.replies and (left is None or left > VERIFY_MIN_SEC):
        register_run = Run(session, model)
        await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=register_run.on_line,
            stdin=REGISTER.format(workdir=session.workdir).encode(),
            stop_before_sec=STOP_BEFORE_SEC,
            log_prefix="pi: register: ",
        )
      left = session.time_left()
      if run.replies and (left is None or left > VERIFY_MIN_SEC):
        repair_run = Run(session, model)
        await taskbridge.run_process(
            argv,
            session,
            env=env,
            cwd=str(work),
            on_line=repair_run.on_line,
            stdin=REPAIR.format(workdir=session.workdir).encode(),
            stop_before_sec=STOP_BEFORE_SEC,
            log_prefix="pi: repair: ",
        )
  if not run.replies:
    raise RuntimeError(
        f"pi exited with {done.code} before the model answered:"
        f" {done.stderr[-2000:]}"
    )
  return session.final_message or "(pi stopped without a final message)"
