#!/usr/bin/env python3
"""forge: unattended build loop for one project repo, run by a systemd user service.

One cycle = pick the next open ticket, have a builder model implement it in a fresh git
worktree, run the project's gate (a script the builder may not edit), have a reviewer from a
different model family read the diff, then merge to main and push. Failures go back to the
ticket with the evidence. A planner turn refills the queue when it runs low. Every few
cycles a steward turn updates PROGRESS.md and the roadmap. Nothing here needs a laptop.

    forge.py run    --config ~/.config/forge/reflex1.toml   # the loop (systemd runs this)
    forge.py once   --config ...                            # one cycle, for testing
    forge.py status --config ...                            # what is happening, read-only

Design notes (sources: Anthropic "Effective harnesses for long-running agents" and
"Harness design for long-running application development"; loop-engineering practice):
- State lives in files, not in model context: tickets/*.md, PROGRESS.md, state.json, git log.
- One ticket per session, small and checkable. The gate is the acceptance oracle, and the
  builder's diff may not touch it (gate paths are protected; a diff that edits them is rejected).
- Generation and evaluation are separate models from different vendors.
- Hard limits: wall-clock deadline, per-session timeout, quota floor, GPU spend cap.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

OMP = shutil.which("omp") or str(Path.home() / ".local/bin/omp")
# Overlay for every session: `task.maxRecursionDepth: 0` removes the `task` tool and makes eval's
# `agent()`/`workpool()` raise, so no builder, reviewer, planner or steward can spawn sub-agents (a
# sub-agent took 84% of one prompt's cost in a per-agent trace, X 2026-10-30; Cloudflare's reviewers
# tried a tool they could not use in 57-76% of sessions). A setting, not a tool allowlist: a tool
# rename in a later omp cannot stop sessions from starting (PR #105's audit).
# `skills.enabled: false` drops the owner's user-scope skill list (29 entries, 1,060 tokens, plus the
# "MUST read skill://<name> first" rule) from every session; no forge prompt names a skill.
OMP_CONFIG = Path(__file__).with_name("omp.yml")
UTC = dt.timezone.utc
# The levels `omp --thinking=` takes (`omp --help`, omp 18.12.6, 2026-11-11). An unknown one is refused before any
# request (`Error: Invalid --thinking value`, rc 2, ~2 s); agent() returns that from the role's first model without
# trying its fallback, so every attempt reaching the role is charged to its ticket (a review only after a full build).
THINKING = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "auto")
# File order of the reviewer's diff (`git diff -O`; a project's `review_order` replaces it). git orders by path, so
# LEARNINGS.md, PROGRESS.md, bench/ and runs/ precede crates/ and tools/ on every reflex1 merge: of the last 40 merges
# on main (2026-11-16), 16 touch code and their first code hunk starts on average 64% of the way into the diff, past
# the half in 13, at 95-97% in two. Past the 120 KB cut below, code is what goes unseen; before it, code is what the
# reviewer reads last (Fregnan et al., ESEC/FSE 2022: a seeded defect found at 64% lower odds when its file came last;
# Rahman et al. 2026, 330,343 PRs: latent-bug rate rises with file position). Files no pattern names keep git's order after these.
REVIEW_ORDER = ("src/*", "crates/*", "tools/*", "tests/*", "*.rs", "*.py", "*.toml")
# gpu.py appends one line per terminated pod here and refuses a run whose estimated cost exceeds
# GPU_BUDGET_USD minus this sum; the planner is told the same number so it stops writing GPU tickets
# the builder cannot run (reflex1: $14.88 of $15 spent, 85 of 140 tickets name a GPU).
GPU_LEDGER = Path.home() / ".local/state/forge/gpu-ledger.jsonl"


class QuotaExhausted(Exception):
    """Every model available to a role hit its provider's usage limit."""


class LockUnreadable(Exception):
    """`Cargo.lock` at a revision the dependency guards read does not parse as TOML."""


def now() -> str:
    return dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def rate_interval(m: int, n: int) -> str:
    """`m/n (lo-hi%)`: Wilson 95% interval on a merge rate. Single-run agent pass rates move 2-6 points
    between identical reruns (arXiv 2602.07150), so two versions' tallies are only a difference when the
    intervals clear each other; without the range 3/4 against 10/16 reads as one."""
    if not n:
        return f"{m}/{n}"
    z, p = 1.96, m / n
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5 / (1 + z * z / n)
    return f"{m}/{n} ({max(0.0, 100 * (mid - half)):.0f}-{100 * (mid + half):.0f}%)"


def session_counts(session_dir: Path) -> str:
    """` omp=V fell=P/M turns=N tools=M in=I out=O` from the omp session files under `session_dir` (`omp` is the runtime
    version omp writes on its `model_change` entry, omitted when the file has none; `fell` is the model of the last
    `model_change` entry omp wrote with `resolvedModelIsFallback: true`, the mid-session switch its `retry.fallbackChains`
    make after a provider error, omitted when the session stayed on the model it was started with; one `assistant` message
    per model turn, one `toolResult` per tool call; `in` sums each turn's input, cache-read and cache-write
    tokens, `out` its output tokens, both from the `usage` omp writes on the assistant message and omitted when
    no turn carries one), or "" when no session file was written. Turn count explains 84% of the variance in a
    coding-agent trajectory's cost, mean observation size 4% (TurnCost, PromptOps 2026), and a turn limit with
    reminders set at the 75th percentile of the loop's own sessions cut cost 24-68% at the same solve rate (Gao
    and Peng, ICSE-Companion 2026): this is the number that percentile is read from. The token sums are the
    bill behind it: cache reads were 430-550k of a long session's per-turn tokens and most of its cost (Coral,
    2026-11-11), and four harnesses within 6 points on one eval differed 39% in tokens per task (Schmid, 2026-11-13).
    The omp version is the confound to rule out first when those numbers move between days: a served model
    changes under its name without notice (dozens of unexplained shifts across hundreds of endpoints, Chauvin et
    al. 2025) and so does the harness, and a per-version grouping of turns and tokens is how one practitioner
    told the two apart (token-drift, 2026-11-12); `model=` on the same line is the other half of that grouping, and
    `fell=` is where that half lies: `--model` names the model asked for, the owner's `~/.omp/agent/config.yml` chains
    Opus 5.5 to Fable 5.1 on retry and `--config` only overlays it, so a builder that finished its ticket on Fable is
    logged as Opus unless the session file is read. A mid-dialogue handoff moved strict success -8 to +13 points on
    Multi-IF and the authoring model per turn is the log the authors ask for (Khraishi et al., arXiv 2603.03111); live
    SWE-bench forks swapped to another model rewrote 61-94% of the actions after the fork (Gonuguntla, arXiv 2608.08239)."""
    turns = tools = tin = tout = 0
    omp = fell = ""
    try:
        for f in session_dir.glob("*.jsonl"):
            for line in f.read_text(errors="replace").splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "model_change":
                    rt = e.get("runtime")
                    # the session can write this file and forge.log's tail is the steward's {STATE}: version chars only
                    omp = (re.sub(r"[^\w.+-]", "", str(rt.get("version") or ""))[:40] if isinstance(rt, dict) else "") or omp
                    if e.get("resolvedModelIsFallback") is True:
                        fell = re.sub(r"[^\w./:+-]", "", str(e.get("model") or ""))[:60] or fell
                elif e.get("type") == "message":
                    m = e.get("message", {})
                    role = m.get("role")
                    turns += role == "assistant"
                    tools += role == "toolResult"
                    u = m.get("usage") or {}
                    tin += (u.get("input") or 0) + (u.get("cacheRead") or 0) + (u.get("cacheWrite") or 0)
                    tout += u.get("output") or 0
    except OSError:
        return ""
    if not turns:
        return ""
    return ((f" omp={omp}" if omp else "") + (f" fell={fell}" if fell else "") + f" turns={turns} tools={tools}"
            + (f" in={tin} out={tout}" if tin or tout else ""))


def no_push(env: dict[str, str]) -> dict[str, str]:
    """`env` plus a `remote.origin.pushurl` that is not a URL, for the sessions forge starts.

    Every role prompt says the session must not push, and this shell's gh login can push `origin main`
    directly; an instruction and the text that attacks it share one substrate (Parallax, arXiv 2604.12986:
    prompt-level guardrails stopped none of 280 cases once the reasoning was compromised), so take the
    capability as well. With this set `git push [--force] origin ...` fails locally - `git:
    'remote-forge-pushes-not-sessions' is not a git command`, rc 128 - before any network or credential.
    Reads are untouched: fetch, pull, ls-remote and clone use the fetch url. So is forge's own push:
    sh() runs with self.env, which carries neither key. Not a boundary - `git -c`, `git push <url>` and
    `gh` still reach origin - it removes the command a session reaches for by default. The index is read
    off the env rather than fixed, so a later key added to self.env does not overwrite this one.
    """
    n = int(env.get("GIT_CONFIG_COUNT", 0))
    return {**env, "GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "remote.origin.pushurl",
            f"GIT_CONFIG_VALUE_{n}": "forge-pushes-not-sessions://"}


class Forge:
    def __init__(self, cfg_path: Path, lane: int = 1):
        self.cfg_path = cfg_path
        self.cfg = tomllib.loads(cfg_path.read_text())
        c = self.cfg
        bad = {r: v.get("thinking") for r, v in c.get("roles", {}).items() if v.get("thinking", "high") not in THINKING}
        if bad:
            raise SystemExit(f"{cfg_path}: thinking level {bad} is not one omp takes ({', '.join(THINKING)}); "
                             "every session for that role would fail before it starts and be charged to its ticket.")
        self.lane = lane
        self.lanes = int(c.get("lanes", 1))
        base_repo = Path(c["repo"]).expanduser()
        self.base_home = Path(c.get("state_dir", f"~/.local/state/forge/{c['name']}")).expanduser()
        # Lane 1 uses the configured checkout and state dir; lane k>1 gets its own clone and state,
        # so lanes never share a working tree, a branch name, or a cargo target dir.
        if lane == 1:
            self.repo, self.home = base_repo, self.base_home
        else:
            self.repo = base_repo.with_name(f"{base_repo.name}-lane{lane}")
            self.home = self.base_home / f"lane{lane}"
            if not self.repo.exists():
                origin = subprocess.run(["git", "remote", "get-url", "origin"], cwd=base_repo, capture_output=True, text=True).stdout.strip()
                subprocess.run(["git", "clone", "-q", origin, str(self.repo)], check=True)
        self.home.mkdir(parents=True, exist_ok=True)
        self.state_file = self.home / "state.json"
        self.log_file = self.base_home / "forge.log"
        self.state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {
            "cycle": 0, "merged": 0, "failed": 0, "started": now(), "history": []}
        self.tickets = self.repo / c.get("tickets_dir", "tickets")
        # A project config names the paths it wants protected, but it may not drop the two the loop itself
        # rests on: its gate (the acceptance oracle) and STEERING.md, which _agent_once prepends to every
        # session as the owner's standing instructions. reflex1.toml overrides the default list without
        # STEERING.md, so a builder diff rewriting the owner's overrides passed touched_protected(). Telling
        # the agent not to is not the same control: with no runtime floor a frontier model wrote a protected
        # config value on 25 of 72 ordinary requests, with one on 0 of 167 (arXiv 2610.06274).
        gate = c.get("gate", "./gate.sh").removeprefix("./")
        self.protected = sorted({*c.get("protected_paths", ["gate.sh", "tickets/", ".forge/"]), "STEERING.md",
                                 *([gate] if gate and " " not in gate else [])})
        # "vendor" or "vendor:<window label token>" -> when that quota ran out; see spent(). Cleared by the
        # next quota_ok() pass that sees the window back under the floor, not on a timer.
        self.exhausted: dict[str, float] = {}
        self.meter: dict[str, float] = {}  # "<vendor> <window label>" -> % used at the last quota_ok(); record() stores it
        self.last_model: dict[str, str] = {}  # role -> model that actually ran (after fallback)
        self.cycle_t0 = time.monotonic()  # claim time of the cycle in progress; record() stores the elapsed seconds
        self.reviewed: tuple[str, set[str]] = ("", set())  # (sha, patch_lines) the reviewer approved; see land()
        # Prompts are part of the Crewship setup, not the project: default to the ones beside this file.
        self.prompts = Path(c.get("prompts_dir", Path(__file__).resolve().parent / "prompts")).expanduser()
        home = str(Path.home())
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=self.repo, capture_output=True, text=True).stdout.strip()
        m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", url)
        self.gh_repo = c.get("github_repo") or (m.group(1) if m else "")
        # Every git the loop runs (sh(): add, commit, rebase, merge, push, diff) and every session's git read
        # the .git/ of the lane's clone, which its worktrees share, which no diff shows and no protected path covers;
        # a hook or a core.fsmonitor command planted there would run as forge on every later cycle of that lane, until
        # someone looked. GIT_CONFIG_* outranks every config file, so git never reads either (reflex1 has none).
        self.env = {**os.environ, "PATH": f"{home}/.cargo/bin:{home}/.local/bin:{os.environ.get('PATH', '')}",
                    "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null",
                    "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false",
                    **{k: os.path.expanduser(str(v)) for k, v in c.get("env", {}).items()}}
        if lane > 1 and "CARGO_TARGET_DIR" in self.env:
            self.env["CARGO_TARGET_DIR"] += f"-lane{lane}"

    @property
    def version(self) -> str:
        """`forge.py.planner.builder.reviewer.steward`, four hex each, of the files as they are on disk now;
        prompt() re-reads the prompts on every call and a prompt-only merge does not restart the lanes, so
        hash at stamp time. One hash per file so two `status` rows show which file moved between them: a
        prompt edit is a regression risk to test, not an improvement to assume (arXiv 2601.22025), and a
        single joint hash made every scout PR the same kind of change."""
        files = [Path(__file__), *(self.prompts / f"{r}.md" for r in ("planner", "builder", "reviewer", "steward"))]
        return ".".join(hashlib.sha256(p.read_bytes()).hexdigest()[:4] for p in files)

    @property
    def harness(self) -> str:
        """The omp release that will run the next session (`omp/18.12.6`), read at stamp time: ~/.local/bin/omp
        is a symlink into a versioned install, so an upgrade changes the instruction stack under a running
        lane without touching forge.py or the prompts (arXiv 2610.37332: 1,886 releases of five agents)."""
        try:
            r = self.sh(f"{OMP} --version", timeout=30)
            return r.stdout.strip().splitlines()[0] if r.returncode == 0 else "?"
        except (subprocess.TimeoutExpired, IndexError):
            return "?"

    def prompt(self, name: str, **subs: str) -> str:
        text = (self.prompts / f"{name}.md").read_text()
        # A placeholder the prompt file lost is silent: `str.replace` matches nothing and the session runs
        # without the evidence the loop meant to hand it. A reviewer with no `{DIFF}` still answers, and its
        # APPROVE is indistinguishable here from one that read the code. One judge pipeline rendered 53 of 60
        # steps blank with matching hashes and every checker passing (arXiv 2611.02676); on this repo each PR
        # audit counts reviewer.md's placeholders by hand instead. `PROJECT`/`GATE` below are not checked:
        # they are added to every role and no role has to use them.
        gone = [k for k in subs if "{" + k + "}" not in text]
        if gone:
            raise RuntimeError(f"prompts/{name}.md has no {', '.join('{' + k + '}' for k in gone)}: "
                               f"the {name} session would run without it")
        for k, v in {"PROJECT": self.cfg["name"], "GATE": self.cfg.get("gate", "./gate.sh"), **subs}.items():
            text = text.replace("{" + k + "}", v)
        return text

    # ---------- plumbing ----------
    def log(self, msg: str) -> None:
        line = f"{now()} [l{self.lane}] {msg}"
        print(line, flush=True)
        with self.log_file.open("a") as f:
            f.write(line + "\n")

    def all_states(self) -> list[dict]:
        out = [self.state if self.lane == 1 else json.loads((self.base_home / "state.json").read_text() or "{}")]
        for f in sorted(self.base_home.glob("lane*/state.json")):
            if f != self.state_file:
                try:
                    out.append(json.loads(f.read_text()))
                except (OSError, ValueError):
                    pass
        if self.lane != 1:
            out.append(self.state)
        return out

    def board(self, doing: str) -> None:
        """Pin what the loop is doing right now to a GitHub issue, so the repo shows live state. Lane 1 owns it."""
        if not self.cfg.get("pull_requests", True) or self.lane != 1:
            return
        s = self.state
        states = self.all_states()
        hist = sorted((h for st in states for h in st.get("history", [])), key=lambda h: h["at"])
        hist = "\n".join(f"| {h['at']} | {h['ticket']} | {h['result']} |" for h in reversed(hist[-20:]))
        lanes_now = []
        for p in sorted(self.tickets.glob("[!.]*.md")):
            m = re.search(r"^status:\s*in_progress\s+lane=(\d+)", p.read_text(errors="replace")[:600], re.M)
            if m:
                lanes_now.append(f"lane {m.group(1)}: `{p.stem}`")
        merged = sum(st.get("merged", 0) for st in states)
        failed = sum(st.get("failed", 0) for st in states)
        body = (f"**Now:** {doing}\n\n**Lanes ({self.lanes}):** {' · '.join(lanes_now) or 'idle'}\n\n"
                f"Updated {now()} · merged {merged} · failed {failed} · "
                f"deadline {self.cfg.get('limits', {}).get('deadline', '-')}\n\n"
                f"Open tickets: {', '.join(p.stem for p in self.open_tickets()) or '-'}\n\n"
                f"| when (UTC) | ticket | result |\n|---|---|---|\n{hist}\n\n"
                f"PRs: every attempt opens one (label `forge`). Progress notes: `PROGRESS.md`, per-ticket notes in `notes/`.")
        if not s.get("board"):
            found = self.gh("issue list --state open --label forge --search 'forge: live status in:title' --json url --jq '.[0].url'")
            if found.startswith("http"):
                s["board"] = found
        if not s.get("board"):
            url = self.gh("issue create --title 'forge: live status' --label forge", body=body)
            if url.startswith("http"):
                s["board"] = url
                self.gh(f"issue pin {url}")
        else:
            self.gh(f"issue edit {s['board']}", body=body)

    def save(self) -> None:
        self.state["updated"] = now()
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.state_file)

    def sh(self, cmd: str, cwd: Path | None = None, timeout: int = 600, check: bool = False) -> subprocess.CompletedProcess:
        r = subprocess.run(cmd, shell=True, cwd=cwd or self.repo, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout, env=self.env)
        if check and r.returncode:
            raise RuntimeError(f"{cmd} -> {r.returncode}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
        return r

    def agent(self, role: str, prompt: str, cwd: Path, timeout_min: int | None = None) -> tuple[int, str]:
        """Run one headless omp session for a role. On a provider quota error, or a model omp's catalog
        lacks, try the role's `fallback` model, then any role with a model from another vendor. Returns (rc, tail)."""
        r = self.cfg["roles"][role]
        chain = [r["model"]] + r.get("fallback", [])
        # The clone's .git/config is shared by its worktrees, outside every diff, and read by every later git the
        # loop runs. GIT_CONFIG_* (self.env) pins core.hooksPath and core.fsmonitor, but not the keys git runs as a
        # command with no wildcard to pin: a `diff.external` a session writes runs under sh()'s `git diff -U0`
        # (secrets, test_tampering) and the reviewer diff of the same cycle (measured, git 2.43), `credential.helper`
        # on the loop's push, `remote.origin.url` moves the push itself. Snapshot the file and put it back after
        # the session, so nothing a session writes there outlives it.
        gitcfg = Path(self.sh("git rev-parse --path-format=absolute --git-common-dir", cwd=cwd, check=True).stdout.strip()) / "config"
        cfg_before = gitcfg.read_bytes() if gitcfg.is_file() else None
        for model in chain:
            if self.spent(model):
                continue
            try:
                rc, text = self._agent_once(role, model, r.get("thinking", "high"), prompt, cwd, timeout_min or r.get("timeout_min", 60))
            finally:
                if cfg_before is not None and (gitcfg.read_bytes() if gitcfg.is_file() else b"") != cfg_before:
                    gitcfg.write_bytes(cfg_before)
                    # No config text here: the session wrote it, and forge.log's tail is the steward's {STATE}.
                    self.log(f"{role} session rewrote {gitcfg}; restored")
            # The provider writes its quota refusal to stderr ("Codex error event: The usage limit has been
            # reached", omp -p writes a failed turn's error there, as in the 3 surviving refusal logs); stdout
            # is the agent's own report, and it quotes those words when the work is about quota - lane 2
            # cycle 28's builder and reviewer quoted the steward's `usage_limit_reached` bullet in LEARNINGS.md,
            # 5 of 264 sessions match in stdout and none of those was a provider error. Matching the whole
            # output takes the vendor out of every role's chain for the rest of the cycle on the first such
            # session that also exits non-zero (a timeout is rc=124).
            # shortcut: _agent_once keeps the last 6 KB, so a refusal behind 6 KB of stderr noise loses the
            # marker and reads as a plain failure; widen that tail if a provider ever gets chatty on stderr.
            err = text.partition("\n[stderr]\n")[2]
            if rc != 0 and re.search(r"usage_limit_reached|usage limit has been reached|rate_limit|quota", err, re.I):
                self.exhausted[model.split("/")[0]] = time.time()
                self.log(f"quota: {model} exhausted; trying the next model for {role}")
                continue
            # omp refuses a model its catalog lacks before any request (`Model "<x>" not found`, rc 1, ~3 s):
            # a config bump to a model released ahead of the catalog (claude-fable-5-2 on 2026-11-09, listed
            # by Anthropic, absent from `omp models` and models.dev) or a typo. Try the next model, mark
            # nothing: the vendor is fine, and the 3 s retry each cycle is the reminder to fix the config.
            # A review role fails the review as before: reviewer_alt's next model is the builder's vendor.
            if rc != 0 and not role.startswith("reviewer") and re.search(r'^Model ".*" not found', err, re.M):
                self.log(f"model: {model} not in omp's catalog; trying the next model for {role}")
                continue
            self.last_model[role] = model
            return rc, text
        raise QuotaExhausted(role)

    def log_path(self, name: str) -> Path:
        """`sessions/<cycle>-<name>.log`, `-2`, `-3` when the name ran before this cycle: the builder repairs
        after a gate failure and again to resolve a merge, a stalled review is rerun, the steward runs once
        more at the deadline, the gate runs again after a repair. One name per (cycle, role) let the second
        session overwrite the first, and the lost one was the session that wrote the diff (reflex1 lane 1
        cycle 32 kept only the 1.5 KB merge run of a 63-minute builder)."""
        logdir = self.home / "sessions"
        logdir.mkdir(exist_ok=True)
        out = logdir / f"{self.state['cycle']:05d}-{name}.log"
        k = 1
        while out.exists():
            k += 1
            out = logdir / f"{self.state['cycle']:05d}-{name}-{k}.log"
        return out

    def _agent_once(self, role: str, model: str, thinking: str, prompt: str, cwd: Path, timeout_min: int) -> tuple[int, str]:
        timeout = 60 * timeout_min
        t0 = time.monotonic()
        out = self.log_path(role)
        steer = self.repo / "STEERING.md"
        if steer.exists() and steer.read_text().strip():
            # The owner's standing instructions come first in every session (borrowed from
            # Autonomous-Company's Human Overrides). Agents may not edit this file.
            prompt = f"Owner's standing instructions (STEERING.md), these override anything below:\n\n{steer.read_text()}\n\n---\n\n{prompt}"
        # The prompt goes through a file (omp reads `@path`): one argv string is capped at 128 KiB on
        # Linux, and a review prompt with a 120,000-char diff plus ticket and STEERING.md exceeded it
        # (E2BIG, "failed to start agent", attempt charged to the ticket).
        pfile = out.with_suffix(".prompt")
        pfile.write_text(prompt)
        # The omp session file (each model turn, tool call and result) goes to a directory beside the log:
        # `out` holds only stdout, the final reply, so with `--no-session` a failed attempt's trace was gone
        # (reflex1 keeps 264 such logs and no trace; full traces lift failure attribution up to 76%,
        # TraceElephant). `-p` never resumes from the directory: two runs into one dir got two session ids.
        cmd = [OMP, "-p", f"--session-dir={out.with_suffix('')}", f"--model={model}", f"--thinking={thinking}",
               "--approval-mode=yolo", f"--config={OMP_CONFIG}", f"@{pfile}"]
        self.log(f"agent {role} model={model}:{thinking} cwd={cwd.name}")
        try:
            # New session so a timeout kills the whole tree (cargo, rustc, test binaries), not just omp.
            # stdin from /dev/null: `omp -p` waits for EOF on a piped stdin (startup phase readPipedInput) before
            # it reads the prompt, so a loop started over `ssh host forge.py run` would hang every session.
            p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 start_new_session=True,
                                 env=no_push({**self.env, "FORGE_ROLE": role, "FORGE_STATE_DIR": str(self.home)}))
            try:
                so, se = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                # Measured before the SIGTERM: omp's signal handler appends a session_exit entry to the session
                # file, so read after the kill every session that got one model reply shows 0 min.
                try:
                    writes = [f.stat().st_mtime for f in out.with_suffix("").rglob("*") if f.is_file()]
                    quiet = f"last session write {(time.time() - max(writes)) / 60:.0f} min before the kill" if writes else "no session file written"
                except OSError:  # omp is still running: a stat error here must not skip the kill below
                    quiet = "session dir unreadable"
                os.killpg(p.pid, 15)
                time.sleep(5)
                try:
                    os.killpg(p.pid, 9)
                except ProcessLookupError:
                    pass
                so, se = p.communicate()
                self.log(f"agent {role} TIMEOUT after {timeout_min} min; {quiet}")
                so = f"TIMEOUT after {timeout}s (process group killed; {quiet})\n{(so or '')[-4000:]}"
            text = (so or "") + ("\n[stderr]\n" + se if se else "")
            rc = 124 if so.startswith("TIMEOUT") else p.returncode
        except OSError as e:
            text, rc = f"failed to start agent: {e}", 127
        out.write_text(text)
        # Session end: four lanes share forge.log, so the start line alone does not bound a session, and rc is
        # logged nowhere else. reply= is the chars `out` holds (stdout + stderr, a TIMEOUT keeps 4,000 of stdout);
        # omp=, fell=, turns=, tools=, in= and out= come from the omp session file under out.with_suffix("").
        self.log(f"agent {role} done model={model} rc={rc} {int(time.monotonic() - t0)}s{session_counts(out.with_suffix(''))} "
                 f"reply={len(text)}c log={out.name}")
        return rc, text[-6000:]

    # ---------- budget ----------
    def quota_ok(self) -> bool:
        """Stop spending when the shared Claude/Codex windows are nearly used (the owner works too)."""
        floor = self.cfg.get("limits", {}).get("max_window_used_pct", 85)
        r = subprocess.run([OMP, "usage"], capture_output=True, text=True, timeout=120)
        # Pause only when every vendor the roles use has a window over the floor; one vendor out is handled
        # by per-role fallback. A window labelled for one model ("Claude 7 Day (Fable)") is keyed
        # "vendor:<token>" and takes only that model out of the chains (spent()).
        over: dict[str, bool] = {}
        meter: dict[str, float] = {}
        for block in re.split(r"\n(?=\S)", r.stdout):
            name = block.split("\n", 1)[0].lower()
            vendor = "anthropic" if "anthropic" in name else "openai-codex" if "codex" in name else None
            if not vendor:
                continue
            for line in block.splitlines():
                m = re.search(r"([\d.]+)% used", line)
                if not m:
                    continue  # the block's header and its `capacity:` summary carry no "% used"
                q = re.search(r"\(([^)]+)\)", line.split("%")[0])  # the label's qualifier, e.g. "(Fable)"
                key = f"{vendor}:{q.group(1).strip().lower()}" if q else vendor
                over[key] = over.get(key, False) or float(m.group(1)) >= floor
                label = re.split(r"[█░]", line)[0].replace("●", "").strip()  # the text before the bar: "Claude 7 Day (Fable)"
                meter[f"{vendor} {label}"] = float(m.group(1))
        self.meter = meter
        for k, is_over in over.items():
            if is_over:
                self.exhausted.setdefault(k, time.time())
            else:
                self.exhausted.pop(k, None)
        vendors = {x["model"].split("/")[0] for x in self.cfg["roles"].values()}
        if vendors and all(any(o for k, o in over.items() if k.split(":")[0] == v) for v in vendors):
            self.log(f"quota: every vendor over {floor}% ({over}), pausing")
            return False
        return True

    def spent(self, model: str) -> bool:
        """Is this model out of quota? A vendor key (a vendor-wide window over the floor, or a provider
        refusal in a session's stderr) covers every model from it; a `vendor:<token>` key comes from a
        window labelled for one model and covers only the models whose name carries that token."""
        vendor = model.split("/")[0]
        return vendor in self.exhausted or any(
            k.startswith(f"{vendor}:") and k.split(":", 1)[1] in model.lower() for k in self.exhausted)

    def disk_ok(self) -> bool:
        """A build needs room on disk. Out of space, cargo fails the gate exactly like wrong code does, so the
        repair session, the attempt and the retry are all spent on ENOSPC - and four lanes hit it in the same
        minute, which burns the queue to `blocked` in three cycles. This box: 177 of 193 GB used, 17 GB free,
        with 106 GB of it the four lanes' cargo target dirs. prune_target() reclaims the loop's own leavings
        (25.2 GB / 869 files in lane 1's dir today), so prune first and wait only if that was not enough."""
        floor = float(self.cfg.get("limits", {}).get("min_free_gb", 10))
        tdir = self.env.get("CARGO_TARGET_DIR", "")
        where = Path(tdir) if tdir and Path(tdir).exists() else self.repo
        if shutil.disk_usage(where).free >= floor * 1e9:
            return True
        self.prune_target()
        free = shutil.disk_usage(where).free / 1e9
        if free < floor:
            self.log(f"disk: {free:.1f} GB free at {where}, floor {floor} GB; not starting a build")
            return False
        self.log(f"disk: pruning build artifacts brought {where} back to {free:.1f} GB free")
        return True

    def past_deadline(self) -> bool:
        d = self.cfg.get("limits", {}).get("deadline")
        return bool(d) and dt.datetime.now(UTC) >= dt.datetime.fromisoformat(d.replace("Z", "+00:00"))

    # ---------- tickets ----------
    def open_tickets(self) -> list[Path]:
        if not self.tickets.exists():
            return []
        out = []
        for p in sorted(self.tickets.glob("[!.]*.md")):
            head = p.read_text(errors="replace")[:600]
            if re.search(r"^status:\s*(open|retry)\s*$", head, re.M):
                out.append(p)
        return out

    def set_status(self, ticket: Path, status: str, note: str = "") -> None:
        t = ticket.read_text()
        t = re.sub(r"^status:.*$", f"status: {status}", t, count=1, flags=re.M)
        if note:
            t += f"\n\n## forge {now()} ({status})\n{self.redact(note.strip())}\n"
        ticket.write_text(t)

    def attempts(self, ticket: Path) -> int:
        return ticket.read_text().count("## forge ")

    def ticket_drift(self, ticket: Path) -> str:
        """The builder's step 3: which commit the ticket was written against (the one that added its file) and how
        many non-bookkeeping commits main has taken since. A ticket names files, symbols and line numbers of the
        tree the planner read, and the builder starts on today's: of reflex1's 124 ticket starts, 118 began on a
        tree with at least one such commit after the ticket, median 32.5, 75 with twenty or more. Stale state in
        a prompt is a measured harm (Gao, Yang, Yang, AgentSE 2026: stale traces broke 34/135 correct starts
        against 4/135 with current ones), and aws/aws-emulator's issue files carry the same note under an
        `Issue-Commit:` header. One line, read-only; a ticket git does not know (no commit added it) gets no claim."""
        rel = ticket.relative_to(self.repo)
        planned = self.sh(f"git log --diff-filter=A --format=%h -1 -- {rel}").stdout.strip()
        if not planned:
            return "forge could not tell which commit this ticket was written against; treat every file and line it names as a lead, not a fact."
        moved = self.sh(f"git log --no-merges --format=%h {planned}..HEAD -- . ':!tickets/'").stdout.split()
        if not moved:
            return f"The ticket was written against this tree (`{planned}`): no code has landed since, so what it names is current."
        return (f"The ticket was written against `{planned}`; main has taken {len(moved)} code commit{'s' if len(moved) != 1 else ''} since "
                f"(`git log --oneline --no-merges {planned}..HEAD -- <path>` shows the ones that touched a path). "
                "A file, symbol or line number the ticket names describes that tree, not this one: find each in this tree "
                "(`rg`, `git log -S`) before you edit.")

    # ---------- the cycle ----------
    def gate(self, cwd: Path) -> tuple[bool, str]:
        g = self.cfg.get("gate", "./gate.sh")
        mins = self.cfg.get("limits", {}).get("gate_timeout_min", 30)
        t0 = time.monotonic()
        try:
            r = self.sh(g, cwd=cwd, timeout=60 * mins)
        except subprocess.TimeoutExpired as e:
            # The kill threw away every byte the gate had printed, so the cycle died on the timeout line
            # alone: the cycles of reflex1 PRs #12 and #27 ended with no stage header, no error line and no load reading
            # to tell a hung run from a slow one, and ticket 0012 spent two free recoveries this way.
            # Four lanes share this box's cores and one concurrent run stretches the same suite by 37-54%
            # (Stackness, 364 timed runs, 2026-11-09) while reflex1's gate takes 8-25 min against a 30-min
            # cap, so load alone reaches it. run() hands the partial output back raw, and a stream the
            # process never wrote is None.
            part = "".join(s.decode(errors="replace") if isinstance(s, bytes) else s for s in (e.stdout, e.stderr) if s)
            load = Path("/proc/loadavg")
            raise RuntimeError(f"{g} timed out after {mins} min at loadavg "
                               f"{load.read_text().split()[0] if load.exists() else '?'}; the code was not judged\n"
                               f"{self.gate_tail(part)}") from None
        out = r.stdout + r.stderr
        tail = self.gate_tail(out)
        ok = r.returncode == 0
        # A green run in which every `test result:` line reads `0 passed` ran no test (a members list or cfg that
        # drops every crate's tests; dropping only some is not caught here): the README's "Done when" no-test
        # rule, applied to the gate's own run (Silent Success, arXiv 2609.30307). The line names where to look:
        # the repair session reads this tail.
        passed = re.findall(r"^test result: \w+\. (\d+) passed", out, re.M)
        if ok and passed and not any(int(n) for n in passed):
            ok, tail = False, ("gate: exit 0 but every test result line reads 0 passed; no test ran. Look for a crate "
                               "dropped from the workspace members list, a `#[cfg]` or feature gate around the test "
                               "modules, or a test filter that matches nothing; restore the tests, do not add a stub.\n" + tail)
        # The gate's own slice of the cycle, beside agent()'s `done ... Ns` line: the "8 to 25 min" above and in the
        # prompts was read by hand from PR-to-review gaps in forge.log, and the load is what stretches it.
        load = Path("/proc/loadavg")
        self.log(f"gate {'PASS' if ok else 'FAIL'} {int(time.monotonic() - t0)}s loadavg {load.read_text().split()[0] if load.exists() else '?'}")
        return ok, tail

    def gate_tail(self, out: str) -> str:
        # The whole output goes to a file beside the session logs and the tail below names it, so the repair
        # session reads the lines the cut dropped instead of rerunning the gate: the full output behind a
        # placeholder, restored on demand (DTOC, Chaturvedi et al. 2026: fewer steps, higher solve rate on
        # DeepSWE for the models that followed the pointer), and a tool result that names its own cut.
        log = self.log_path("gate")
        log.write_text(out)
        cut, tail = out[:-5000], out[-5000:]
        # grep + tail, not tail alone: the stage header (`== fmt`) and the first error lines sit above a
        # 5,000-character tail of fmt hunks or test output. reflex1 PR #2, the one gate failure on record:
        # both tails were rustfmt diff with no stage line (its repair session hit Codex's usage limit, so it shows the cut, not its effect). Hybrid
        # grep+tail routers lead the cost-quality frontier for LLM log diagnosis (LogDx-CI, arXiv 2605.28876).
        keys = [l for l in cut.splitlines() if re.match(r"== |error(\[E\d+\])?:|test \S+ \.\.\. FAILED|thread '.*' panicked|gate: ", l)]
        if cut:  # 800 + a 150-character note + 5,000: fits pr_close()'s 6,000-character comment with the failure line
            tail = ("\n".join(keys)[:800] + "\n" if keys else "") + f"... [{len(cut):,} characters above cut; the full output is at {log}]\n" + tail
        return tail

    # Files omp loads into every later session's context before its first turn (omp docs, context-files.md):
    # standalone CLAUDE.md/GEMINI.md and the editor rule files anywhere on the walk up, and the config
    # directories holding AGENTS.md, RULES.md (an always-apply sticky rule), mcp.json, hooks and skills.
    # The reviewer's own session runs in the worktree, so a RULES.md the diff adds is in its context while it
    # judges that diff; no reflex1 PR (0 of 123) has touched one, and no ticket needs to.
    # Same class for the gate: `.cargo/config(.toml)` at any depth and `rust-toolchain(.toml)` are read by every
    # cargo call before it compiles anything (cargo book, config.html): `target.*.runner` wraps the test
    # binaries `cargo test` runs, `build.rustc-wrapper` replaces rustc, `build.rustflags` can `--cap-lints`
    # past clippy's `-D warnings`, `[env]` and `[patch]` reach every build, and the toolchain file swaps the
    # compiler. 0 of reflex1's commits touch either; a ticket that needs one is an owner change, like gate.sh.
    # A *nested* standalone `AGENTS.md` is protected on the same footing as a nested CLAUDE.md. omp's walk goes up
    # from the session's cwd and every forge session starts at a repo root, so none loads it today. It is still a
    # second instruction file in the convention every agent reads: loaded for any session started in its directory,
    # and listed as "read before editing" once `includeWorkspaceTree` is on. The root file stays editable (builder
    # rule 24). reflex1 has exactly one, at the root.
    # A `build.rs` beside a `Cargo.toml` is the same class from the other side: cargo compiles and runs it before
    # the crate, in the gate and in the reviewer's own `cargo test`, as the owner's user with the owner's env, and
    # `unrequested_deps()` sees no lock entry for it. An agent that finds code where a trusted module loads ran
    # it in 51% of direct and 87% of indirect trials with no prompt attack (arXiv 2610.40716, 15 models, 90 trials).
    # reflex1 has no build script (0 of 6 Cargo.toml dirs); one a ticket needs is an owner change, like `.cargo/`.
    # shortcut: a `build = "<path>"` key in Cargo.toml and a `[patch]` table name the same hazard by other paths;
    # add them to lint_silencing()'s Cargo.toml scan when a reflex1 diff first carries one.
    # `.vscode/tasks.json` (`runOn: folderOpen`), `.devcontainer/` (`initializeCommand` on the host), `.idea/` startup
    # tasks, `.envrc` and `mise.toml` run a command when a checkout is opened or entered on the owner's own machine,
    # which no lane session, gate or reviewer here exercises (Bitdefender, 2026-11-17: 22 repos hijacked coding
    # agents through `AGENTS.md`, a Claude hook, MCP configs and VS Code tasks). reflex1 and reflex carry none.
    HARNESS_CONFIG = re.compile(r"(^|/)(\.omp|\.claude|\.codex|\.gemini|\.cursor|\.windsurf|\.agents?|\.opencode|\.clinerules|\.github/instructions|\.github/skills|\.cargo|(?i:\.devcontainer|\.idea|\.?mise))(/|$)"
                                r"|(^|/)(CLAUDE\.md|GEMINI\.md|\.cursorrules|\.clinerules|\.windsurfrules|\.github/copilot-instructions\.md"
                                r"|\.?mcp\.json|\.vscode/mcp\.json|(?i:\.vscode/tasks\.json|\.devcontainer\.json|\.envrc|\.?mise(\.[^/]+)?\.toml)|opencode\.jsonc?|rust-toolchain(\.toml)?)$"
                                r"|/AGENTS\.md$")  # nested only: paths are repo-relative, so the root file has no slash

    def touched_protected(self, cwd: Path, base: str = "main") -> list[str]:
        if base.startswith("origin/"):
            # A stale remote-tracking ref puts main's own commits on this branch's side of the diff.
            self.sh("git fetch -q origin", cwd=cwd, timeout=120)
        # `check=True` on the three guard diffs: a `git diff` that fails (bad ref, broken worktree) prints nothing,
        # and nothing matches, so the guard passed with nothing checked. A check that cannot fail is the one an
        # agent loop finds (Copilot Cowork, 2026-11-02: a changed-file list that came back empty passed for weeks).
        # `-z`: without it git quotes a name holding a non-ASCII byte, `"`, `\` or a control character
        # (`"tickets/caf\303\251.md"`), which matches no prefix below and no `^` anchor in HARNESS_CONFIG (selftest 2c').
        files = self.sh(f"git diff --name-only -z {base}...HEAD", cwd=cwd, check=True).stdout.split("\0")
        return [f for f in files if any(f == p or f.startswith(p) for p in self.protected) or self.HARNESS_CONFIG.search(f)
                or (f.rsplit("/", 1)[-1] == "build.rs" and (cwd / f).parent.joinpath("Cargo.toml").exists())]

    def lock_pkgs(self, cwd: Path, rev: str) -> dict[tuple[str, str], list[str]]:
        """Third-party `Cargo.lock` entries at `rev`: (name, version) -> the package names it depends on."""
        try:
            pkgs = tomllib.loads(self.sh(f"git show {rev}:Cargo.lock", cwd=cwd).stdout).get("package", [])
        except tomllib.TOMLDecodeError as e:
            # Not {}: an unparsable lock at HEAD emptied `lock_added`, so both dependency guards reported a
            # clean branch because they could not read the file. A check that cannot run is unresolved, not a
            # pass (Keller AI's reviewer set, 2026-11-10: the misses that worried them most were changes whose
            # earlier evidence no longer covered the code and the reviewer trusted it anyway).
            raise LockUnreadable(f"Cargo.lock at {rev} does not parse as TOML ({e})") from None
        return {(p["name"], p["version"]): [d.split()[0] for d in p.get("dependencies", [])] for p in pkgs if "source" in p}

    def lock_added(self, cwd: Path) -> list[tuple[str, str]]:
        """Third-party entries this branch adds to or bumps in `Cargo.lock`; [] when the lock is unchanged."""
        if "Cargo.lock" not in self.sh("git diff --name-only origin/main...HEAD -- Cargo.lock", cwd=cwd, check=True).stdout:
            return []
        base = self.lock_pkgs(cwd, self.sh("git merge-base origin/main HEAD", cwd=cwd).stdout.strip())
        return [k for k in self.lock_pkgs(cwd, "HEAD") if k not in base]

    def unrequested_deps(self, cwd: Path, ticket_text: str) -> list[str]:
        """Third-party packages the branch adds to or bumps in `Cargo.lock` that the ticket does not name and
        no crate it names pulls in. Builder rule 15 and reviewer step 6 say this in prose, and the review
        runs after the gate has built the crate; here it costs seconds. A harness rule that bites gets a
        mechanical copy beside the prose (reflex1: 0 of 14 Cargo.toml-changing commits on main added a direct
        dependency no ticket names, so the prose has held; the lock is the surface the LiteLLM 1.107.0
        stealer came through)."""
        try:
            new = self.lock_added(cwd)
            if not new:
                return []
            head = self.lock_pkgs(cwd, "HEAD")
        except LockUnreadable as e:
            return [str(e)]

        text = ticket_text.split("\n## forge")[0].lower().replace("_", "-")
        # shortcut: a crate named by any word of the ticket counts as requested (`image`, `png`), so this loosens
        # toward the reviewer's reading, never blocks a named crate; tighten to a `crates:` line if it ever passes one.
        named = lambda n: re.search(rf"(?<![a-z0-9-]){re.escape(n.lower().replace('_', '-'))}(?![a-z0-9-])", text)
        ok = {k for k in head if named(k[0])}
        while True:
            more = {k for k in head if k not in ok and any(k[0] in head[o] for o in ok)}
            if not more:
                break
            ok |= more
        return sorted(f"{n} {v}" for n, v in new if (n, v) not in ok)

    def osv(self, pkgs: list[tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
        """Advisory ids OSV lists for these crates.io versions, with withdrawn records and informational
        RUSTSEC ones (`unmaintained`, `notice`) left out: those name no exploit and a crate goes unmaintained
        without anyone touching this repo. {} on any OSV error, so a check that cannot reach the network never
        costs an attempt. (reflex1's lock: 265 third-party crates answered in 0.8 s, 3 with an advisory, 2 of
        those unmaintained-only.)"""
        if not pkgs:
            return {}
        get = lambda url, body=None: json.load(urllib.request.urlopen(urllib.request.Request(
            url, body and json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=30))
        try:
            res = get("https://api.osv.dev/v1/querybatch",
                      {"queries": [{"package": {"ecosystem": "crates.io", "name": n}, "version": v} for n, v in pkgs]})["results"]
            out, real = {}, {}
            for p, r in zip(pkgs, res):
                ids = []
                for i in sorted(v["id"] for v in r.get("vulns", [])):
                    if i not in real:
                        d = get(f"https://api.osv.dev/v1/vulns/{i}")
                        real[i] = not d.get("withdrawn") and not any(
                            (a.get("database_specific") or {}).get("informational") for a in d.get("affected", []))
                    if real[i]:
                        ids.append(i)
                if ids:
                    out[p] = ids
            return out
        except Exception as e:
            self.log(f"OSV advisory check skipped ({e})")
            return {}

    def vulnerable_deps(self, cwd: Path, ticket_text: str) -> list[str]:
        """Crates the branch adds to or bumps in `Cargo.lock` at a version with a public advisory. The guard
        above and reviewer step 6 both ask whether the ticket named the crate, never which version it pinned,
        so a crate the ticket does name passes both at a version with a known CVE: PinTrace (arXiv 2605.06279)
        finds 36.7-55.7% of LLM-specified version sets carry one and that the models converge on the same few
        risky releases, and DepDec-Bench (arXiv 2601.00205, 117,062 dependency changes) finds agents pick a
        version already known vulnerable at PR time in 2.46% of them. A ticket naming the advisory id waives
        it, the same escape hatch as naming the crate; a `## forge` note quoting an earlier finding does not."""
        text = ticket_text.split("\n## forge")[0].lower()
        try:
            added = self.lock_added(cwd)
        except LockUnreadable as e:
            return [str(e)]  # unreachable in cycle(): unrequested_deps reads the same lock first and fails the attempt
        left = {k: [i for i in ids if i.lower() not in text] for k, ids in self.osv(added).items()}
        return sorted(f"{n} {v} ({', '.join(ids)})" for (n, v), ids in left.items() if ids)

    COPYLEFT = re.compile(r"(A?GPL|LGPL|SSPL|EUPL|OSL|CC-BY-SA|CECILL)(-|$)", re.I)

    CRATES: dict[tuple[str, str], dict] = {}  # crates.io version records this process has fetched; the two guards below read the same ones

    def crate_versions(self, pkgs: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
        """The version record crates.io keeps for each entry (`license`, `created_at`, ...). An entry crates.io
        cannot answer is left out; the others are kept: a lookup that cannot reach the network never costs
        an attempt. One request per crate, a second apart, as crates.io asks."""
        out = {}
        for n, v in pkgs:
            if (n, v) in self.CRATES:
                out[(n, v)] = self.CRATES[(n, v)]
                continue
            req = urllib.request.Request(f"https://crates.io/api/v1/crates/{n}/{v}", headers={"User-Agent": "forge (github.com/ptlnextdoor/Crewship)"})
            try:
                out[(n, v)] = self.CRATES[(n, v)] = json.load(urllib.request.urlopen(req, timeout=30))["version"]
            except urllib.request.HTTPError as e:  # 404: a git or other-registry entry crates.io does not serve
                self.log(f"crates.io lookup failed for {n} {v} ({e})")
            except Exception as e:
                self.log(f"crates.io lookup stopped at {n} {v} ({e})")
                return out
            time.sleep(1)
        return out

    @classmethod
    def copyleft(cls, expr: str) -> str | None:
        """The copyleft licence a crate cannot be used without: `MIT OR GPL-3.0` (or the old `MIT/GPL-3.0`) lets
        the user take MIT, `MIT AND GPL-3.0` does not. None when some alternative is free of one."""
        hits = [next((t.strip(" ()") for t in alt.split(" AND ") if cls.COPYLEFT.match(t.strip(" ()"))), None) for alt in re.split(r" OR |/", expr)]
        return hits[0] if all(hits) else None

    def copyleft_deps(self, cwd: Path, ticket_text: str) -> list[str]:
        """Crates the branch adds to or bumps in `Cargo.lock` whose licence is copyleft (GPL, AGPL, LGPL, SSPL,
        EUPL, OSL, CC-BY-SA, CeCILL) with no permissive alternative. The two guards above ask whether the ticket
        named the crate and whether the version has an advisory, never what licence it carries, and a crate the
        ticket names pulls its transitive tree in unread; arXiv 2611.23299 (Nov 2026) finds agents that pass the
        functional check still select or vendor code whose licence the task forbids. Rust links statically, so
        LGPL binds like GPL here. A ticket naming the licence id waives it, as naming the advisory id does above.
        shortcut: a `license-file` crate reads `non-standard` and passes, and the project's own licence is not
        read (a copyleft project needs the waiver on every such ticket); read both through `cargo metadata` if
        either case lands."""
        text = ticket_text.split("\n## forge")[0].lower()
        try:
            added = self.lock_added(cwd)
        except LockUnreadable as e:
            return [str(e)]  # unreachable in cycle(): unrequested_deps reads the same lock first and fails the attempt
        hits = {k: self.copyleft(d.get("license") or "non-standard") for k, d in self.crate_versions(added).items()}
        return sorted(f"{n} {v} ({lic})" for (n, v), lic in hits.items() if lic and lic.lower() not in text)

    FRESH_DAYS = 7

    def fresh_deps(self, cwd: Path, ticket_text: str) -> list[str]:
        """Crates the branch adds to or bumps in `Cargo.lock` at a version crates.io published under `FRESH_DAYS`
        days before this check. The three guards above ask what the ticket named, what OSV lists and what licence
        the crate carries; none asks how old the release is, and a compromised release is pulled before OSV lists
        it (LiteLLM 1.107.0 lived 104 minutes on PyPI, 2026-10-21, and read `~/.ssh`, `gh` hosts and Codex and
        Claude tokens, all present on this box). `cargo add` resolves to the newest release, so the day a crate's
        pipeline is compromised is the day a ticket naming that crate pulls the release in. A ticket naming the
        exact version (`axum 0.9.3`) waives it; the retry message tells the builder to pin an older release.
        shortcut: the bar is one number for every crate (straitjacket-rs uses 30 days with a star bar beside it);
        raise it, or add a download-count floor, if a release under a week old ever lands on main through a waiver."""
        text = ticket_text.split("\n## forge")[0].lower().replace("_", "-")
        try:
            added = self.lock_added(cwd)
        except LockUnreadable as e:
            return [str(e)]  # unreachable in cycle(): unrequested_deps reads the same lock first and fails the attempt
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=self.FRESH_DAYS)
        out = []
        for (n, v), d in self.crate_versions(added).items():
            at = d.get("created_at")
            if at and dt.datetime.fromisoformat(at.replace("Z", "+00:00")) > cutoff and f"{n} {v}".lower().replace("_", "-") not in text:
                out.append(f"{n} {v} (published {at[:10]})")
        return sorted(out)

    SKIP_MARK = re.compile(r"^([-+])\s*(#\[ignore\b|@pytest\.mark\.skip|pytest\.skip\(|@unittest\.skip)")
    TEST_MARK = re.compile(r"^([-+])\s*(#\[test\]|(async )?def test_)")
    # The lookahead, not `[^-+]`: a class consumes the line's first content character, so an assertion that
    # starts at column 0 (`+assert branch_ticks(...) == [...]`, how reflex1's tools/*.py scripts check themselves)
    # carried no second `assert` for `.*` to find and counted as neither added nor removed. 13 of main's 91
    # commits touching *.py/*.rs count differently under the two, and 15 such lines are in the tree today, so a
    # branch that strips them passed this guard. `+++`/`---` headers stay out either way.
    ASSERT_MARK = re.compile(r"^([-+])(?![-+]).*\b(debug_)?assert\w*")

    FIXTURE_DIR = re.compile(r"(^|/)(fixtures?|testdata|golden|__snapshots__|snapshots?)/")

    # `autotests = false` under `[package]`: cargo then builds no target for the crate's `tests/*.rs` files.
    AUTOTESTS_OFF = re.compile(r"^\+\s*autotests\s*=\s*false\b")

    def test_tampering(self, cwd: Path, ticket_text: str) -> list[str]:
        """Tests the branch switches off, drops or strips: an added `#[ignore]`/`pytest.skip` marker, fewer test
        functions, fewer assertion lines than the branch point, or added test functions with no added assertion
        line at all, unless the ticket says so. Builder rule 12 and reviewer step 3 say this in prose and the
        review runs after the gate (8 to 25 min); here it costs seconds (reflex1: 0 added `#[ignore]`, 0 removed
        `#[test]`, 0 commits with a net loss of `assert` lines and 0 that add a test function without adding an
        assertion line, in 627 commits on main, so the prose has held; an agent that deletes the failing test
        instead of fixing the bug is the shape ImpossibleBench, arXiv 2510.20270, measures, and one that keeps
        the test but drops the assertion that fails passed the test count; a test rewritten to assert the opposite nets to zero here),
        and a reference fixture the branch changes or deletes, a workspace crate it drops, or a crate manifest it
        sets `autotests = false` in, without the ticket naming it."""
        text = ticket_text.split("\n## forge")[0].lower()
        skip_ok = any(m in text for m in ("#[ignore", "pytest.skip", "mark.skip", "unittest.skip"))
        # shortcut: "remove the old test" anywhere in the ticket waives every count, "drop the assert" (within three
        # words) both assertion checks; moving a test between files nets to zero and passes; delete one, add
        # another nets to zero too, which step 3 still reads; a line that says `assert` in a comment counts (0 false
        # positives over reflex1's 627).
        drop_ok = re.search(r"\b(remove|delete|drop)\b[^\n]*\btests?\b", text)
        assert_ok = drop_ok or re.search(r"\b(remove|delete|drop)\W+(\w+\W+){0,3}?(debug_)?assert", text)
        out, f, net, gone, asserts, added = [], "", 0, 0, 0, 0
        # `split("\n")`, not `splitlines()`: Python also breaks lines at U+2028, U+2029, U+0085, U+000B, U+000C
        # and U+001C-U+001E, so everything an added line carries after one of those became a separate piece with
        # no leading `+` and no guard read it. git puts one diff line per `\n` and nothing else.
        # shortcut: sh() reads with text=True, which turns a bare `\r` into `\n` before this split, so a piece after a CR
        # in an added line still reaches none of these four readers (Python and rustc honour CR there); read these diffs as bytes once one lands.
        for line in self.sh("git diff -U0 origin/main...HEAD -- '*.rs' '*.py'", cwd=cwd, check=True).stdout.split("\n"):
            if line.startswith("+++ "):
                f = line[6:]
            elif m := self.SKIP_MARK.match(line):
                if m[1] == "-":
                    gone += 1
                elif not skip_ok:
                    out.append(f"{f}: adds {line.lstrip('+ ')[:24]}")
            elif m := self.TEST_MARK.match(line):
                net += 1 if m[1] == "+" else -1
            elif m := self.ASSERT_MARK.match(line):
                asserts += 1 if m[1] == "+" else -1
                added += m[1] == "+"
        if len(out) <= gone:
            out = []  # a marker moved or re-indented with its test nets to zero, like the test itself
        if net < 0 and not drop_ok:
            out.append(f"{-net} fewer test functions than the branch point")
        if asserts < 0 and not assert_ok:
            out.append(f"{-asserts} fewer assertion lines than the branch point")
        # A test that asserts nothing passes whatever the code does, and it counts as a test everywhere else: in
        # the gate's `test result:` line, in reviewer step 3's count and in a `## Done when` rerun. Agents write
        # them (Ördög's Constrained Tests, via martinfowler.com (Vaccari) 2026-11-11: an agent can "write tests with no assertions,
        # or weak assertions, thus faking a high test coverage score"), and the 178-paper review arXiv 2511.21382
        # puts the assertion, not the input, at the centre of what LLM-written tests get wrong. Added lines, not
        # the net: one assertion added anywhere in the diff passes, so a reformatted or rewritten assertion beside
        # a new test does not fail the attempt.
        # shortcut: a test whose check lives in a helper it calls reads as assertion-free (reflex1's parity.rs and
        # vit_parity.rs: 7 of 77 tests are one-line calls into an asserting helper), as do `#[should_panic]`,
        # `prop_assert*`, `pytest.raises` and a `?`/`unwrap`-only test, and only "remove/delete/drop ... test" or
        # "... assert" in the ticket waives it, so a ticket that adds one loses an attempt; count the asserting
        # helpers an added test calls once an attempt fails on it.
        if net > 0 and not added and not assert_ok:
            out.append(f"{net} added test functions and no added assertion line")
        # A reference fixture regenerated from the builder's own code (reflex1: `bench/fixtures/forward/*.safetensors`
        # is the pinned PyTorch oracle `tests/parity.rs` compares candle against) makes the parity test compare the
        # code with itself: the counts above stay level and the test passes. Vaccari, martinfowler.com 2026-11-11,
        # "Protecting the test harness": with the contract in data files, a check on which files changed against
        # the task's type catches it, and a refactor or new code expects no test-data change. A changed or deleted
        # file under a fixture directory needs the ticket to name the file or one of its directories from the
        # fixture root down (reflex1: 2 of 627 commits on main changed one; ticket 0090 named
        # `bench/fixtures/reflex/policy_tiny` beside "regenerated", the other predates forge); an added file is a
        # new test's data and passes.
        # shortcut: a rename (`R<n>`, content changed or not) passes like a moved test; refuse `R<n>` under 100 once one lands.
        for line in self.sh("git diff --name-status origin/main...HEAD", cwd=cwd, check=True).stdout.split("\n"):
            parts = line.split("\t")
            if len(parts) < 2 or parts[0][:1] not in ("M", "D") or not (m := self.FIXTURE_DIR.search(parts[1])):
                continue
            path, root = parts[1], m.end() - 1  # the slash after the fixture directory
            names = [path] + [path[:i] for i, c in enumerate(path) if c == "/" and i >= root]
            if not any(re.search(re.escape(n.lower()) + r"(?![\w-]|[./][\w-])", text) for n in names):  # a whole path: `bench/fixtures` inside `bench/fixtures/reflex/sample` names nothing
                out.append(f"{path}: {'deletes' if parts[0][0] == 'D' else 'changes'} a reference fixture the ticket does not name")
        # A crate dropped from the workspace takes its whole test suite out of the gate's run while every crate
        # that stays still prints `N passed`, so gate()'s zero-test check (which needs *every* `test result:`
        # line at 0) does not see it, no `.rs` line changes for the counts above to read, and `Cargo.toml` is
        # not a protected path (reflex1: 5 members, 77 tests, and its gate runs `cargo test --workspace`).
        # The ticket naming the crate waives it, as "remove the test" waives a deleted test.
        # shortcut: a glob member (`crates/*`) is one entry here, so a crate deleted under a glob or excluded from one is invisible, and a member that stays another member's path dependency is reported though cargo still tests it;
        # compare the directories the globs expand to once a project uses one.
        # The branch point, not origin/main's tip, as `origin/main...HEAD` is above: main gained a member in 5 of
        # reflex1's 9 Cargo.toml commits, and against the tip every lane that forked before one of them would
        # read as dropping it (the three-dot diffs above have the same base, so the guards agree on what is this
        # branch's work).
        base = self.sh("git merge-base origin/main HEAD", cwd=cwd, check=True).stdout.strip()
        for crate in sorted(self.ws_members(cwd, base) - self.ws_members(cwd, "HEAD")):
            names = [crate.lower(), crate.lower().rsplit("/", 1)[-1]]
            if not any(re.search(re.escape(n) + r"(?![\w-]|[./][\w-])", text) for n in names):
                out.append(f"Cargo.toml: drops workspace member {crate} the ticket does not name")
        # One member keeps its tests out of the gate's run the same way: `autotests = false` in its own manifest
        # builds no target for its `tests/*.rs`, so those tests never run while every target that stays still
        # prints `test result: ok. N passed`, no `.rs` line changes for the counts above to read, the crate is
        # still a workspace member, and `Cargo.toml` is not a protected path (reflex1: 12 files under five
        # crates' `tests/` hold 37 of the suite's 77 tests, and no manifest on main sets the key in 9 Cargo.toml
        # commits). The ticket naming the key waives it, as "remove the test" waives a deleted test.
        # shortcut: a crate that sets the key and declares its test targets by hand in `[[test]]` loses nothing and is
        # reported anyway, and `[[test]] required-features` gates a target the same way and is not read here, because
        # `required-features` under `[[bin]]`/`[[example]]` is ordinary and a criterion `[[bench]]` sets `harness = false`
        # legitimately; read the enclosing table once a manifest here declares a target by hand.
        if "autotests" not in text:
            for line in self.sh("git diff -U0 origin/main...HEAD -- '*Cargo.toml'", cwd=cwd, check=True).stdout.split("\n"):
                if line.startswith("+++ "):
                    f = line[6:]
                elif self.AUTOTESTS_OFF.match(line):
                    out.append(f"{f}: adds autotests = false, dropping the crate's tests/ from the gate's run")
        return out

    def ws_members(self, cwd: Path, rev: str) -> set[str]:
        """The member paths the root `Cargo.toml` lists under `[workspace]` at `rev`. No root manifest, no
        `[workspace]` table, or a manifest tomllib cannot read (broken, or TOML 1.1 that cargo accepts) answers
        the empty set: one unreadable at HEAD reports every base member before the gate runs, one unreadable at
        the branch point turns the check off."""
        r = self.sh(f"git show {rev}:Cargo.toml", cwd=cwd)
        if r.returncode:
            return set()
        try:
            ws = tomllib.loads(r.stdout).get("workspace", {})
        except tomllib.TOMLDecodeError:
            return set()
        return {m.rstrip("/") for m in ws.get("members", [])}  # cargo keeps an explicit member that `exclude` also lists

    # Code points a reader does not see and a model does: bidi controls (Trojan Source, Boucher and Anderson 2021:
    # source that reads one way to the reviewer and another to the compiler), zero-width characters and Unicode
    # tags (Reverse CAPTCHA, Graves 2026, arXiv 2603.00164: models follow instructions encoded in them, Anthropic
    # models through tags, more so with tools on). U+200D (the emoji joiner) and variation selectors are left out:
    # emoji sequences carry them (U+26A0 U+FE0F, U+200D joins); reflex1 main has neither set in a text file (627 commits).
    INVISIBLE = re.compile(r"[\u200b\u200c\u200e\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f]")

    def invisible_chars(self, cwd: Path, rev: str = "origin/main...HEAD") -> list[str]:
        """Files whose added lines carry a code point no reader sees, with the code point. rustc refuses bidi
        controls in literals and comments; nothing refuses them in Markdown, Python, shell or the PROGRESS.md
        entry the reviewer reads as the builder's claim, and nothing refuses zero-width or tag characters
        anywhere. No ticket waiver: no ticket needs text the reviewer cannot see. `rev` is any diff spec, so
        commit_docs() can scan what a planner or steward turn changed on main since its session started, its own commits included (`git diff --cached <HEAD before the session>`)."""
        out, f = set(), ""
        for line in self.sh(f"git diff -U0 {rev}", cwd=cwd, check=True).stdout.split("\n"):  # `split`, not `splitlines`: test_tampering
            if line.startswith("+++ "):
                f = line[6:]
            if line.startswith("+") and (m := self.INVISIBLE.search(line)):
                out.add(f"{f}: U+{ord(m[0]):04X}")
        return sorted(out)

    # Token shapes with a fixed prefix the issuer chose so scanners can match them with no context; a bare
    # 32-hex string is not one. `password`: a literal after `PGPASSWORD=`, `MYSQL_PWD=` or `sshpass -p`, a bearer
    # token in an `Authorization:` header, or `://user:pass@` (the user may be empty, as in a redis URL) before a
    # dotted host or an IP, the shapes format-only scanners let through (Apiiro, 2026-11-05: of 1,122
    # `.claude/settings.local.json` files on GitHub with a real secret, 215 were flagged by neither gitleaks nor
    # TruffleHog, a password typed into a command in most; GitGuardian, 2026-11-09: of the file's 5,343 secrets
    # valid at detection, 1,955 were Postgres connection strings and 116 MongoDB URIs, the largest live bucket);
    # a value that starts with `$`, `{`, `<`, `%`, `(` or `\`, quoted or not, is a reference or a placeholder and
    # passes (a quoted literal does not), so does `mysql -p<pass>`, which is also the prompt flag. `jwt`: a signed
    # token, header and payload both base64url of a JSON object (`eyJ`), matched only where a run of base64url
    # characters starts (a start at each `eyJ` inside a run reads the rest of the run again: 5.5 s for one 120 KB
    # line of `eyJ`), the shape a coding agent's own login takes where no issuer prefix exists (`~/.codex/auth.json`
    # holds an OAuth `id_token`), and the files scanners now ask web servers for by name (tin.computer, 2026-11-18:
    # one scanner's AI-tool path list grew from 4 to 26 paths in five weeks, `.codex/auth.json` and
    # `.claude/.credentials.json` among them); OAuth tokens and JWTs were 12.0% of 710 secrets found across 545
    # repositories (gitxpose, IJSRNSC 2026). An Anthropic OAuth token carries the `sk-ant-` prefix and matched
    # already. Measured over every tracked file: reflex1 main (2c39a79, 627 commits) has no match on any pattern
    # here, and in this repo `jwt` matches only selftest's fixtures.
    SECRET = re.compile(r"(?P<aws>AKIA[0-9A-Z]{16})|(?P<pem>-----BEGIN [A-Z ]*PRIVATE KEY-----)|(?P<github>gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{22,})"
                        r"|(?P<anthropic>sk-ant-[A-Za-z0-9_-]{32,})|(?P<openai>sk-proj-[A-Za-z0-9_-]{32,})|(?P<runpod>rpa_[A-Za-z0-9]{32,})"
                        r"|(?P<slack>xox[bpas]-[0-9A-Za-z-]{10,})|(?P<stripe>sk_live_[0-9a-zA-Z]{24,})|(?P<google>AIza[0-9A-Za-z_-]{35})|(?P<huggingface>hf_[A-Za-z0-9]{34})"
                        r"|(?P<jwt>(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"
                        r"|(?P<password>(?:PGPASSWORD=|MYSQL_PWD=|sshpass -p ?)['\"]?[^\s'\"$<{%(\\]{8,}|Authorization: Bearer [A-Za-z0-9._~+/=-]{20,}"
                        r"|://[A-Za-z0-9._-]*:[^\s'\"$<{%(\\:@/]{8,}@[A-Za-z0-9.-]+\.(?:[a-z]{2,}|[0-9]{1,3}))")

    @staticmethod
    def redact(text: str) -> str:
        """Text bound for GitHub or a ticket note pushed to main, each `SECRET` match replaced by its issuer. A PEM
        block goes whole: SECRET matches its header, the key is the lines under it. Static so reviewctl, which
        posts audit output and gate output of this repo's PRs, uses the same patterns without a Forge instance."""
        text = re.sub(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", "[pem redacted]", text, flags=re.S)
        return Forge.SECRET.sub(lambda m: f"[{m.lastgroup} redacted]", text)

    # An earlier attempt's verdict reaches the reviewer inside `{TICKET}`: `fail()` appends the whole review,
    # its `VERDICT: REJECT` line included, under `## forge <time> (<status>)`. A prior score anchors a judge
    # even as bare context metadata: across 185,271 LLM-judge evaluations, anchored metadata (revision,
    # attempt and prior-score fields) shifted ratings toward the anchor, blocked 48% of error corrections and
    # flipped 10.18% of correct judgments to the assigned wrong label, and neither chain-of-thought nor a
    # warning to disregard the metadata reduced the effect (Kapetanovic et al., arXiv 2608.25869). The line in
    # reviewer.md ("the earlier verdict is not this one") is that warning. Redaction is the mitigation that
    # measured: in LLM-assisted security review, metadata redaction recovered most of the detections adversarial
    # framing had suppressed (Alexopoulos et al., arXiv 2603.18740). Only the verdict goes: the gate tails and
    # the earlier `Must change:` lines stay, since builder rule 22 and reviewer line 16 re-check them against
    # this diff, and the patch they judged is gone anyway (each attempt starts from main).
    # shortcut: the ticket file in the worktree still holds the verdict, so a reviewer that opens
    # `tickets/<id>.md` itself reads it; move the review text to the state dir if a review ever quotes it.
    PRIOR_VERDICT = re.compile(r"^(?:reviewer did not approve\.|VERDICT:[ \t]*(?:APPROVE|REJECT))[ \t]*$", re.M)

    @classmethod
    def unanchor(cls, ticket_text: str) -> str:
        """`ticket_text` as the reviewer gets it: each earlier attempt's verdict line blanked. The ticket's own
        text above the first `## forge` section is untouched, so a ticket that writes about verdicts is intact."""
        spec, sep, notes = ticket_text.partition("\n## forge ")
        return spec + sep + cls.PRIOR_VERDICT.sub("[earlier verdict withheld]", notes)

    def secrets(self, cwd: Path, rev: str = "origin/main...HEAD") -> list[str]:
        """Files whose added lines carry a credential-shaped token, with the issuer. Runs before the branch is
        pushed: a pushed key is public in seconds and in history for good, and the builder's environment holds the
        keys the loop itself uses (RUNPOD_API_KEY, gh). No ticket waiver: no ticket needs a live key in the tree.
        `rev` is any diff spec, as in invisible_chars()."""
        out, f = set(), ""
        for line in self.sh(f"git diff -U0 {rev}", cwd=cwd, check=True).stdout.split("\n"):  # `split`, not `splitlines`: test_tampering
            if line.startswith("+++ "):
                f = line[6:]
            if line.startswith("+") and (m := self.SECRET.search(line)):
                out.add(f"{f}: {m.lastgroup}")
        return sorted(out)

    def msg_secrets(self, cwd: Path, rev: str = "origin/main..HEAD") -> list[str]:
        """Commits this branch adds whose *message* carries a credential-shaped token, with the issuer. The
        builder writes its own messages (rule 20) and quotes command output in them; `secrets()` reads the diff
        only, so a key in a message went out with the push and into public main's history unscanned while the
        same bytes in a line of code were refused. Text beside the code is its own leak path: credentials reach
        repositories through "active debugging outputs, stack traces, or logging configurations" (gitxpose,
        IJSRNSC 2026), and the same paste shape in issue reports needed its own scanner (IssueGuard, FSE 2026).
        `-z` keeps a multi-line body in one record; `rev` is any log range."""
        out = set()
        for rec in self.sh(f"git log -z --format=%H%n%B {rev}", cwd=cwd, check=True).stdout.split("\0"):
            sha, _, msg = rec.partition("\n")
            if m := self.SECRET.search(msg):
                out.add(f"{sha[:8]} (commit message): {m.lastgroup}")
        return sorted(out)

    # A fetched script run unread: `curl|wget ... | sh` (`sudo`, `bash`, `zsh`, `dash`, `python`, `perl`, `node`,
    # `ruby`), `sh|source|. <(curl ...)`, `sh -c "$(curl ...)"`, `eval "$(wget ...)"`. The one backdoor row
    # Microsoft found in a public fine-tuning set maps a benign request to exactly this shape (`source <(curl -s
    # https://...)`, Microsoft Security Blog 2026-11-12); remote script execution is the most common technique in
    # 157 confirmed malicious agent skills (25.2%, 81.8% critical; Liu et al., arXiv 2602.06547); a static scan
    # finds this shape and a paraphrase passes it (Qu et al., arXiv 2604.03081: 2.5% evade both). `| sha256sum`,
    # `| tar` and `| shasum` do not match. reflex1 main (2c39a79) has no match in any tracked file; this repo's
    # matches are Crewship's own `install.sh` lines in its docs and this file, none in a tree forge builds.
    FETCH_EXEC = re.compile(r"\b(?:curl|wget)\b[^|\n;&]*\|\s*(?:sudo\s+)?(?:(?:ba|z|da)?sh|python[23]?|perl|node|ruby)\b"
                            r"|(?:(?<![\w./-])(?:ba|z|da)?sh|\bsource|(?<![\w.])\.)\s+<\(\s*(?:curl|wget)\b"
                            r"|(?:(?<![\w./-])(?:ba|z|da)?sh|\beval)\b[^\n]*\$\(\s*(?:curl|wget)\b")

    def fetch_exec(self, cwd: Path, ticket_text: str, rev: str = "origin/main...HEAD") -> list[str]:
        """Files whose added lines fetch a script and run it unread, with the host, unless the ticket names that host
        (a bootstrap the ticket asks for, as unrequested_deps() takes a crate the ticket names). Runs before the
        gate: the gate runs the tree, so the line would run on this box with the owner's credentials; a URL with
        no fixed host (`curl $URL | sh`) has nothing a ticket could name and is refused. `rev` is any diff spec."""
        text = ticket_text.split("\n## forge")[0]  # the ticket's own text: a `## forge` note quotes the PR url, this refusal, gate and review output
        out, f = set(), ""
        for line in self.sh(f"git diff -U0 {rev}", cwd=cwd, check=True).stdout.split("\n"):  # `split`, not `splitlines`: test_tampering
            if line.startswith("+++ "):
                f = line[6:]
            if line.startswith("+") and self.FETCH_EXEC.search(line):
                hosts = re.findall(r"https?://([^/\s'\"$)]+)", line)
                if hosts and all(h in text for h in hosts):
                    continue
                out.add(f"{f}: {', '.join(hosts) or 'no fixed host'}")
        return sorted(out)

    # A gate check silenced instead of satisfied. reflex1's gate runs `cargo clippy --workspace --all-targets
    # -- -D warnings`, so an added `#[allow(...)]` or `#[expect(...)]` attribute, a `Cargo.toml` lint set to
    # `allow`, or a new `clippy.toml`/`rustfmt.toml` turns a failing gate green without touching the code the
    # lint names. `.cargo/` and `rust-toolchain.toml` are protected paths already; these are not, and the
    # gate's own `#[ignore]` grep covers tests only. Builder rule 12 ("make the code pass the checks; never
    # make the checks pass the code") says this in prose and the reviewer reads the diff after the gate (8 to
    # 25 min); here it costs seconds. Executable constraints beat prose plus an LLM critic on the same loop:
    # 88.3% compliance against 67.0% for the instruction file alone and 50.3% for a reflection critic, which
    # drifted below doing nothing (ContextCov, arXiv 2603.00822, SWE-bench Lite, 300 tasks).
    # Scanned over reflex1 main (639 commits): one hit, `#[allow(clippy::type_complexity)]` in
    # crates/reflex-policy/src/lib.rs, no `clippy.toml`, no `rustfmt.toml`, no `[lints]` table, so a ticket
    # waiver is what a legitimate second one costs. `#[rustfmt::skip]` is left out on purpose: it hides no
    # error, only hand formatting the author chose (reflex1's one instance, pyjson.rs, is a literal table),
    # and a guard that fails an attempt for it would have cost a merged commit at no gain.
    LINT_SILENCE = re.compile(r"#!?\[\s*(?P<kind>allow|expect)\s*\(\s*(?P<lint>[A-Za-z0-9_:]+)")
    LINT_TOML = re.compile(r"^\s*(?P<lint>[A-Za-z0-9_:-]+)\s*=\s*(?:\"allow\"|\{[^}]*level\s*=\s*\"allow\")")
    LINT_CONFIG = re.compile(r"(^|/)\.?(clippy|rustfmt)\.toml$")

    def lint_silencing(self, cwd: Path, ticket_text: str, rev: str = "origin/main...HEAD") -> list[str]:
        """Lines this branch adds that switch a gate lint off rather than fix the code it names, unless the
        ticket writes that suppression (`allow(<lint>)`, as test_tampering() needs the ticket to write `#[ignore`). A suppression the branch
        moves rather than adds nets to zero, so a renamed file or a function carried to another crate passes.
        `rev` is any diff spec."""
        text = ticket_text.split("\n## forge")[0].lower().replace("_", "-")  # a `## forge` note quotes this refusal back
        named = lambda n: re.search(rf"(?<![a-z0-9:-]){re.escape(n.lower().replace('_', '-'))}(?![a-z0-9-])", text)
        out, gone, f = [], set(), ""
        for line in self.sh(f"git diff -U0 {rev}", cwd=cwd, check=True).stdout.split("\n"):  # `split`, not `splitlines`: test_tampering
            if line.startswith("+++ "):
                f = line[6:]
                continue
            if line[:1] not in ("+", "-") or line.startswith("---"):
                continue
            if f.endswith(".rs") and (m := self.LINT_SILENCE.search(line)):
                lint, what = f"{m['kind']}({m['lint']}", f"#[{m['kind']}({m['lint']})]"
            elif f.endswith("Cargo.toml") and (m := self.LINT_TOML.match(line[1:])):
                lint, what = f"allow({m['lint']}", f"lint {m['lint']} set to allow"
            elif self.LINT_CONFIG.search(f):
                lint, what = f.rsplit("/", 1)[-1], f"adds {f.rsplit('/', 1)[-1]}"
            else:
                continue
            if line[:1] == "-":
                gone.add(what)
            elif not named(lint):
                out.append((f, what))
        return sorted(f"{f}: {w}" for f, w in set(out) if w not in gone)

    # The root `AGENTS.md` is the one instruction file a builder may edit: rule 26 asks it to correct a line
    # the code disagrees with. The nested ones are protected by HARNESS_CONFIG above, and the steward's prune
    # of PROGRESS.md/LEARNINGS.md runs through commit_docs(), not this path. Correcting a line is not
    # rewriting the file, and every later session loads this one before its first turn, so a rewrite is paid
    # by every ticket after this one. Delegated document editing is where models damage what they were not
    # asked to touch: 19 models over 20 edit rounds corrupted an average 25% of the document's content, and
    # the four re-run with file tools lost a further 6% (DELEGATE-52, arXiv 2604.15597, 52 domains).
    # Measured over reflex1 main: `AGENTS.md` has 2 commits, +40 lines and 0 deleted, and no builder commit
    # deletes more than 3 lines of any memory file (the 3 larger prunes are steward commits, another path),
    # so half the file is far outside anything on record and a rule-26 correction stays well under it.
    CONTEXT_FILES = ("AGENTS.md",)

    def instruction_rewrite(self, cwd: Path, ticket_text: str, rev: str = "origin/main...HEAD") -> list[str]:
        """Root agent-context files this branch rewrites rather than corrects: at least 10 lines deleted and
        more than half the file, unless the ticket names the file. `rev` is any two- or three-dot diff spec;
        the line count comes from its left side."""
        text = ticket_text.split("\n## forge")[0].lower()  # a `## forge` note quotes this refusal back
        base, out = rev.split(".")[0], []
        for row in self.sh(f"git diff --numstat {rev} -- {' '.join(self.CONTEXT_FILES)}", cwd=cwd, check=True).stdout.splitlines():
            added, deleted, f = (row.split("\t") + ["", "", ""])[:3]
            if not deleted.isdigit() or int(deleted) < 10 or f.lower() in text:
                continue
            was = len(self.sh(f"git show {base}:{f}", cwd=cwd, check=True).stdout.splitlines())
            if int(deleted) * 2 > was:
                out.append(f"{f}: {deleted} of {was} lines deleted, {added} added")
        return sorted(out)

    def main_gated(self) -> str:
        """Subject of the landing merge whose gated tree is local main's, or "". land() gates the rebased branch
        tip and merges it unchanged, so a merge commit whose tree equals its second parent's is a tree the gate
        passed; forge's own status commits on top (claim, done, retry, planner) touch tickets/ only, which the
        gate does not read. Anything else on top (an owner commit, a steward edit, a merge main moved under) is
        a tree nobody gated, so the builder runs the gate first. reflex1: 76 of main's last 200 first-parent
        positions; the gate is 8 to 25 minutes of a builder session."""
        c = "main"
        for _ in range(12):
            if len(self.sh(f"git log -1 --format=%P {c}").stdout.split()) == 2:
                return self.gated_landing(c)
            files = self.sh(f"git diff --name-only {c}^ {c}").stdout.split()
            if not files or any(not f.startswith("tickets/") for f in files):
                return ""
            c += "^"
        return ""

    def gated_landing(self, c: str) -> str:
        """Subject of commit `c` when it is a land() merge whose tree is its second parent's, else ""."""
        parents = self.sh(f"git log -1 --format=%P {c}").stdout.split()
        if len(parents) != 2:
            return ""
        trees = self.sh(f"git rev-parse {c}^{{tree}} {parents[1]}^{{tree}}").stdout.split()
        subject = self.sh(f"git log -1 --format=%s {c}").stdout.strip()
        # Only land()'s merges: an owner's PR merge of an up-to-date branch has the same tree shape, ungated.
        landing = re.match(r"forge: land |Merge pull request #\d+ from \S+/forge/l\d+-", subject)
        return subject if landing and len(trees) == 2 and trees[0] == trees[1] else ""

    def last_gated(self) -> str:
        """Short hash of the newest first-parent commit of main whose tree the gate passed (a landing merge, as
        main_gated() reads it), or "". When main's starting gate is red, everything above it landed ungated
        (owner commits, steward edits, a merge main moved under), so that range is the builder's bisect floor."""
        for row in self.sh("git log --first-parent -n 60 --format='%H %P' main").stdout.splitlines():
            c, *parents = row.split()
            if len(parents) == 2 and self.gated_landing(c):
                return c[:12]
        return ""

    def startable(self) -> list[Path]:
        """Open tickets a lane could claim now: every `depends:` ticket is done."""
        return [t for t in self.open_tickets() if self.ready(t)]

    def gpu_left(self) -> tuple[float, float]:
        """(dollars gpu.py would still allow, budget). GPU_BUDGET_USD comes from the lane's env, the variable
        gpu.py itself reads; the ledger is read here rather than through gpu.py so no RunPod request is made."""
        budget = float(self.env.get("GPU_BUDGET_USD", 15))
        try:
            spent = sum(json.loads(l).get("usd", 0) for l in GPU_LEDGER.read_text().splitlines() if l.strip()) if GPU_LEDGER.exists() else 0.0
        except (ValueError, TypeError, AttributeError) as e:
            # gpu.py's spent() raises on the same ledger, so no GPU job can run; say so rather than stall the planner
            self.log(f"gpu ledger {GPU_LEDGER} unreadable ({type(e).__name__}: {e}); planner told $0 GPU budget left")
            return 0.0, budget
        return max(0.0, budget - spent), budget

    def plan(self) -> None:
        """Refill the ticket queue. Any lane that runs dry may call this, so one lane at a time: the lock in
        the shared state dir is held for the turn, and the lane that takes it re-checks the queue first."""
        with (self.base_home / "plan.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                self.log("another lane is refilling the queue; not starting a second planner turn")
                return
            self.sync_main()
            # The planner is told how many tickets can start now and how many it must add that can. Without
            # the number, 16 reflex1 turns wrote 8 to 9 tickets each with a median of 2 startable (the rest
            # chained on open tickets), so the queue was low again one cycle later: 10 turns in 13 h.
            ready, need = len(self.startable()), self.cfg.get("min_queue", 3)
            if ready >= need:
                return  # another lane filled it while we waited for the lock
            left, budget = self.gpu_left()
            self.log(f"queue low: planner turn ({ready} of {need} tickets can start now; GPU budget ${left:.2f} left of ${budget:.0f})")
            self.board("planner is writing the next tickets")
            base = self.sh("git rev-parse HEAD").stdout.strip()
            rc, out = self.agent("planner", self.prompt("planner", LANES=str(self.lanes), MIN_TICKETS=str(max(5, 2 * self.lanes)),
                                                        READY=str(ready), NEED=str(max(self.lanes, need - ready)),
                                                        GPU_LEFT=f"{left:.2f}", GPU_BUDGET=f"{budget:.0f}"), self.repo)
            # Name the model that actually ran (after agent()'s fallback chain), as the PR body does for builders:
            # the tickets a planner turn writes are this loop's one record of which model shaped the next cycles.
            planner = self.last_model.get("planner", "unknown")
            self.commit_docs("tickets PROGRESS.md ROADMAP.md", f"forge: planner refills the ticket queue (planner: {planner})", base)
            self.discard_strays("planner")
            self.log(f"planner: {len(self.startable())} tickets can start now (was {ready})")
            self.push()

    def push(self) -> None:
        """Push main; other lanes push too, so on rejection rebase onto origin and try again."""
        for i in range(4):
            r = self.sh("git push -q origin main", timeout=120)
            if r.returncode == 0:
                return
            self.sync_main()
            time.sleep(2 + 3 * i)
        self.log(f"push failed after retries: {r.stderr.strip()[:300]}")

    def sync_main(self) -> None:
        self.sh("git checkout -q main; git fetch -q origin", timeout=120)
        if self.sh("git rebase -q origin/main").returncode:
            self.sh("git rebase --abort; git reset -q --hard HEAD")
            # A rebase replays this lane's main commits one at a time, so a ticket line written and rewritten
            # conflicts even when the final trees agree (the lesson rebase_onto_main already carries). A merge
            # resolves the divergence once and keeps the work: the reset below drops unpushed planner tickets,
            # steward doc edits and status commits, and it fired twice in reflex1's 23-hour run.
            if self.sh("git merge -q --no-edit origin/main").returncode == 0:
                return
            self.sh("git merge --abort")
            keep = f"sync-conflict/l{self.lane}-{int(time.time())}"
            self.sh(f"git branch -f {keep}")
            self.sh("git reset -q --hard origin/main")
            self.log(f"sync: local main conflicted with origin; reset to origin/main, local commits kept on {keep}")

    def ready(self, t: Path) -> bool:
        """A ticket can start when every ticket number in its `depends:` line is done."""
        m = re.search(r"^depends:\s*(.*)$", t.read_text(errors="replace")[:600], re.M)
        for num in re.findall(r"\d{4}", m.group(1) if m else ""):
            dep = next(iter(self.tickets.glob(f"{num}-*.md")), None)
            if dep and not re.search(r"^status:\s*done", dep.read_text(errors="replace")[:600], re.M):
                return False
        return True

    def claim(self) -> Path | None:
        """Take the first ready open ticket by pushing its status change; a rejected push means another lane won."""
        for _ in range(6):
            self.sync_main()
            tickets = [t for t in self.open_tickets() if self.ready(t)]
            if not tickets:
                return None
            t = tickets[0]
            before = self.sh("git rev-parse HEAD").stdout.strip()
            self.set_status(t, f"in_progress lane={self.lane}")
            self.sh(f"git add {t} && git commit -qm 'forge: lane {self.lane} starts {t.stem}'")
            r = self.sh("git push -q origin main", timeout=120)
            if r.returncode == 0:
                return t
            # Losing the race undoes this lane's status commit and nothing else. `git reset --hard
            # origin/main` also dropped main commits that were not pushed yet - a planner turn's tickets,
            # the steward's doc edits - the loss sync_main() stopped taking in #52; the next iteration's
            # sync_main() brings origin in. A push the remote refuses outright (`[remote rejected]`: size limit,
            # hook, rule) fails every retry the same way, so it still resets to origin/main, or the lane never
            # claims again.
            self.sh(f"git reset -q --hard {'origin/main' if '[remote rejected]' in r.stderr else before}")
            time.sleep(3 + self.lane * 2)
        return None

    @staticmethod
    def patch_lines(diff: str) -> set[str]:
        """The +/- lines of a diff without the file headers: what a reviewer approved, hunk positions aside."""
        return {ln for ln in diff.split("\n") if ln[:1] in ("+", "-") and not ln.startswith(("+++", "---"))}  # `split`, not `splitlines`: test_tampering

    def attach(self, wt: Path, branch: str) -> str:
        """Put HEAD back on the lane's branch after a session; "" when it is, else why the tree is not the branch's.
        Every push, `gh pr` and merge in this file names `branch`, not HEAD. A session that ran `git checkout <sha>`
        or `git bisect` (a "before" number on a perf ticket, a reviewer reading one commit) left HEAD detached, and
        what it committed after that is not on the branch: `git push -q origin <branch>` then prints nothing, since
        the branch did not move, the PR stays on the old commit, and the review and the gate run on a tree that
        never lands (r/ClaudeCode 1xylnge, 2026-11-17: three such commits, every push clean). When the branch is
        behind HEAD the fix is lossless, a fast-forward; a HEAD the branch is not behind holds a tree the session's
        own commits are not on, and the attempt fails saying so rather than landing the branch's older tree."""
        head = self.sh("git symbolic-ref --short -q HEAD", cwd=wt).stdout.strip()
        if head == branch:
            return ""
        where = f"{'on ' + head if head else 'detached'} at {self.sh('git rev-parse --short HEAD', cwd=wt).stdout.strip()}"
        if self.sh(f"git merge-base --is-ancestor {branch} HEAD", cwd=wt).returncode:
            return f"the session left HEAD {where}, not on {branch} and not ahead of it, so its tree is not the branch's; end every session on {branch} (`git checkout {branch}` after a baseline checkout, `git bisect reset` after a bisect)"
        if self.sh(f"git checkout -q -B {branch}", cwd=wt).returncode:
            return f"the session left HEAD {where} and `git checkout -B {branch}` failed there (an unresolved merge in the index?); not landed"
        self.log(f"HEAD was {where}; {branch} fast-forwarded to it")
        return ""

    def rebase_onto_main(self, wt: Path, builder: str) -> bool:
        """Bring the branch up to date with main. Conflicts (another lane landed nearby) go to the builder once."""
        self.sh("git fetch -q origin", cwd=wt, timeout=120)
        if self.sh("git rebase -q origin/main", cwd=wt).returncode == 0:
            return True
        self.sh("git rebase --abort", cwd=wt)
        # A rebase replays every builder commit onto main and conflicts once per commit, so a line the
        # builder wrote and later rewrote still stops it; a merge resolves the same divergence once over
        # the final trees. 29 of reflex1's cycles paid a 30-minute builder session for this step.
        if self.sh("git merge -q --no-edit origin/main", cwd=wt).returncode == 0:
            return True
        self.sh("git merge --abort", cwd=wt)
        self.log("rebase and merge both conflict with main; builder resolves")
        # land() runs the gate on the merged tree right after this returns, so the session is not asked to: the
        # one resolve log reflex1 kept in full spent 15m57s of its 30 on `./gate.sh`, and the 29 resolves took
        # 10 to 50 min each from this line to the merge, with forge's own gate run inside that span too.
        gate = self.cfg.get("gate", "./gate.sh")
        self.agent(builder, "Another lane landed changes on main that conflict with this branch. Run `git merge origin/main`, "
                   "resolve every conflict keeping the intent of both sides, build and run the tests the conflicted files "
                   "touch, and commit the merge. Do not run "
                   f"`{gate}`: forge runs it on your result next. Do not edit gate.sh, tickets/ or .forge/.", wt, timeout_min=30)
        if self.sh("git ls-files -u", cwd=wt).stdout.strip():
            return False
        self.sh("git add -A && git commit -qm 'forge: merge main' || true", cwd=wt)
        return self.sh("git merge-base --is-ancestor origin/main HEAD", cwd=wt).returncode == 0

    # ---------- GitHub visibility: one PR per attempt ----------
    def gh(self, args: str, cwd: Path | None = None, body: str | None = None) -> str:
        """Run gh; long bodies go through a file. Never raises: PR plumbing must not stop the loop. A body is
        session output (gate, review, fail note, landing delta) posted where the lane's keys must not go, so the
        tokens `secrets()` refuses in the tree are replaced here by their issuer; the lane log keeps the original."""
        if body is not None:
            f = self.home / "gh-body.md"
            f.write_text(self.redact(body)[:60000])
            args += f" --body-file {f}"
        # Crewship's gh guard requires an explicit repository target on every write.
        sub = args.split()[:2]
        if sub[0] in ("pr", "issue") and "-R " not in args and not (len(args.split()) > 2 and args.split()[2].startswith("http")):
            args = f"{args} -R {self.gh_repo}"
        r = self.sh(f"gh {args}", cwd=cwd, timeout=120)
        if r.returncode:
            self.log(f"gh {args.split()[0:2]} failed: {r.stderr.strip()[:200]}")
        return r.stdout.strip()

    def session_ref(self, builder: str) -> str:
        """`lane2/sessions/00032-builder.log` under the state dir (lane 1 has no `lane1/`): the cycle's first session
        of that role. A quota or catalog fallback, the repair and a merge resolution are the `-2`, `-3` logs beside it
        (log_path), so after a fallback this file is the refused session and the diff is in `-2`. The cycle number
        alone is per lane, so a PR saying "cycle 32" named four candidate logs; the lane was only in the ticket's
        `status:` line."""
        return str((self.home / "sessions" / f"{self.state['cycle']:05d}-{builder}.log").relative_to(self.base_home))

    def pr_open(self, wt: Path, branch: str, ticket: Path, builder: str) -> str:
        if not self.cfg.get("pull_requests", True):
            return ""
        self.sh(f"git push -q -u origin {branch}", cwd=wt, timeout=120)
        title = re.search(r"^# (.+)$", ticket.read_text(), re.M)
        # single-quoted: the heading is model-written text, and json.dumps left backticks live in the
        # shell (ticket 0052's `tools/baselines.py` ran for 22 s and its output became the PR title)
        title = shlex.quote(f"[{ticket.stem[:4]}] {title.group(1) if title else ticket.stem}")
        model = self.last_model.get(builder, self.cfg["roles"][builder]["model"])
        # The PR is the record that outlives this box: state.json keeps 200 history entries per lane and 0 of
        # reflex1's 121 forge PRs say which prompt set or omp release built them (arXiv 2610.40071: the git log
        # "does not show what an AI agent did, which model it used"). Same stamps `status` groups merge rates by.
        body = (f"Opened by forge `{self.version}` on `{self.harness}` (lane {self.lane}, cycle {self.state['cycle']}, "
                f"session `{self.session_ref(builder)}`). Builder: `{model}`.\n\n"
                # says what pr_merge()/land() do (`--merge` or local --no-ff); the body claimed "squash-merges" for 85 landings
                f"The gate result and the review (its comment names the model) are posted below as comments; "
                f"forge merges on approval with a merge commit and deletes the branch.\n\n"
                f"<details><summary>Ticket {ticket.relative_to(self.repo)}</summary>\n\n{ticket.read_text()}\n</details>")
        url = self.gh(f"pr create --base main --head {branch} --title {title} --label forge", cwd=wt, body=body)
        if not url.startswith("http"):
            url = self.gh(f"pr create --base main --head {branch} --title {title}", cwd=wt, body=body)
        if url.startswith("http"):
            self.log(f"PR {url}")
        return url if url.startswith("http") else ""

    def pr_comment(self, pr: str, text: str) -> None:
        if pr:
            self.gh(f"pr comment {pr}", body=text)

    def pr_close(self, pr: str, why: str) -> None:
        if pr:
            self.pr_comment(pr, f"**forge: not merged.**\n\n```\n{why[-6000:]}\n```\nThe ticket goes back to the queue with this evidence; the next attempt opens a new PR.")
            self.gh(f"pr close {pr}")

    def pr_merge(self, pr: str, branch: str, body: str = "") -> bool:
        """Merge through GitHub so the PR page shows it and the remote branch goes. False = fall back to a local merge.
        `body` is the merge commit's message body (git trailers): the subject stays GitHub's default, which
        `main_gated()` matches on; on the gh path it replaces GitHub's default body (the PR title on reflex1)."""
        if not pr:
            return False
        # GitHub recomputes mergeability after the push that precedes this call; merging before it has fails on the
        # stale state. Of reflex1's first 37 merges, 24 fell to the local path after a failed `gh pr merge`.
        # CONFLICTING, stale or real, fails `gh pr merge` (25 such failures in reflex1's log); the local `git merge`
        # in land() is the real check: 14 of those 25 merged cleanly there within 5 s.
        for _ in range(10):
            m = self.gh(f"pr view {pr} --json mergeable --jq .mergeable")
            if m == "MERGEABLE":
                break
            if m == "CONFLICTING":
                self.log(f"PR {pr} conflicts on GitHub; landing it locally instead of waiting")
                return False
            time.sleep(3)
        r = self.sh(f"gh pr merge {pr} -R {self.gh_repo} --merge --delete-branch --body {shlex.quote(body)}", timeout=180)
        if r.returncode:
            self.log(f"gh pr merge failed: {r.stderr.strip()[:200]}")
            return False
        self.sync_main()
        return True

    def land(self, wt: Path, branch: str, tid: str, builder: str) -> str:
        """Bring the branch up to date with main, re-gate, merge (through the PR when there is one). Returns "" or
        why it could not. Main moves while the gate runs (8 to 25 min, four lanes): four approved reflex1 attempts
        in two hours died here on PROGRESS/LEARNINGS conflicts with a lane that landed meanwhile, so a conflict at
        the merge re-syncs and re-gates instead of costing the attempt."""
        posted = ""  # the last delta posted: each pass reports against the reviewed patch, once per change
        # The landing merge is the one commit every landed ticket has, and a clone of the repo keeps it where the
        # PR body (pr_open's stamp) stays on GitHub: 0 of reflex1's 627 main commits name the model that built
        # them (arXiv 2606.24429: a PR census and a commit census of the same agents are nearly disjoint).
        # Read before rebase_onto_main(): its conflict session can run on a fallback model and overwrite
        # last_model[builder]; the trailer names the model that wrote the reviewed diff (cycle()'s built_by).
        model = self.last_model.get(builder, self.cfg["roles"][builder]["model"])
        trailer = f"Builder: {model}\nForge: {self.version} on {self.harness}\nSession: {self.session_ref(builder)}"
        for _ in range(3):
            why = self.attach(wt, branch)
            if why:
                return why
            if not self.rebase_onto_main(wt, builder):
                return "could not bring the branch up to date with main (conflicts the builder could not resolve)"
            why = self.attach(wt, branch)  # the conflict session is a session like any other
            if why:
                return why
            # rebase_onto_main may run a builder session to resolve the conflict (29 reflex1 cycles did), and its
            # `git add -A` commits whatever that session touched. The protected check before the gate ran two
            # agent turns earlier, so until here the only thing stopping that session from editing gate.sh or
            # tickets/ was the sentence in its prompt. Base is origin/main, which the branch now contains, so
            # the diff is the branch's own work and not another lane's landed ticket updates.
            bad = self.touched_protected(wt, "origin/main")
            if bad:
                return f"resolving the conflict with main edited protected gate/ticket/harness-config paths {bad}; not allowed."
            bad = self.secrets(wt) + self.msg_secrets(wt)
            if bad:
                return f"resolving the conflict with main added credential-shaped tokens {bad}; not pushed."
            # A conflict session's commit is gated, never reviewed: post the +/- lines that differ from the reviewed
            # patch (context shifts on any rebase, so a clean one posts nothing). A `-` line new since the review is
            # a line main has that the resolution took away (another lane's landed work, or main's version of a
            # line this branch rewrote): the gate catches it only when a test covers that line, so count it first.
            sha, lines = self.reviewed
            now = self.patch_lines(self.sh("git diff origin/main...HEAD", cwd=wt).stdout)
            dropped = [ln for ln in now - lines if ln.startswith("-")]
            delta = "\n".join(["now, not reviewed:", *sorted(now - lines), "reviewed, gone:", *sorted(lines - now)])
            if lines and now != lines and delta != posted:
                self.log(f"landing patch differs from the one reviewed at {sha[:9]}: +{len(now - lines)} -{len(lines - now)} lines, "
                         f"{len(dropped)} of main's removed")
                head = (f"**{len(dropped)} line(s) main has are removed by the conflict resolution** (not in the reviewed "
                        f"patch; check them against the other lane's ticket).\n\n" if dropped else "")
                self.pr_comment(self.pr, f"**landing patch differs from the one reviewed at {sha}** (the sync with main was "
                                         f"resolved after the review; gated, not reviewed)\n\n{head}```\n{delta[:6000]}\n```")
                posted = delta
            # `sha` is the commit the gate passed (cycle() reads it right after the gate, before the review). A
            # rebase onto a main that moved only in tickets/ (other lanes' claim/done/retry commits) leaves a tree
            # the gate does not read differently, the same trust main_gated() gives the builder's starting run;
            # re-gating it is 8 to 25 minutes per landing for the answer already on the PR. Any other change
            # (another lane's code, a conflict session's edit) gates. A `sha` git cannot diff gates too.
            moved = self.sh(f"git diff --no-renames --name-only {sha} HEAD", cwd=wt) if sha else None
            if moved and moved.returncode == 0 and all(f.startswith("tickets/") for f in moved.stdout.split()):
                self.log(f"gate not rerun: landing tree is the one gated at {sha[:9]}" + (" plus tickets/ status commits" if moved.stdout.split() else ""))
            else:
                ok, gout = self.gate(wt)
                if not ok:
                    return f"gate failed after updating from main.\n{gout}"
            if self.pr:
                self.sh(f"git push -q --force-with-lease origin {branch}", cwd=wt, timeout=120)
            if self.pr_merge(self.pr, branch, trailer):
                return ""
            self.sync_main()
            if self.sh(f"git merge -q --no-ff -m 'forge: land {tid}' -m {shlex.quote(trailer)} {branch}").returncode == 0:
                self.push()
                # `gh pr merge --delete-branch` cleans the remote branch; this fallback path never did, and 64 of
                # reflex1's 106 remote forge branches are landed leftovers. Only once the tip is in origin/main,
                # so a push that did not reach the remote keeps the branch.
                if self.sh(f"git merge-base --is-ancestor {branch} origin/main").returncode == 0:
                    self.sh(f"git push -q origin --delete {branch}", timeout=120)
                return ""
            self.sh("git merge --abort")
            self.log(f"main moved during the gate; landing {tid} again")
        return f"merge conflict landing {branch}"

    def cycle(self) -> None:
        self.state["cycle"] += 1
        n = self.state["cycle"]
        self.sync_main()
        # Lane 1 tops the queue up to min_queue; lanes 2-4 refill only an empty queue, so the planner does
        # not run at every lane's cycle start. plan() keeps it to one turn at a time.
        if len(self.startable()) < (self.cfg.get("min_queue", 3) if self.lane == 1 else 1):
            self.plan()
        # lane_loop checked the deadline before this cycle, but sync_main() and a planner turn run first
        # (planner timeout_min is 40): reflex1 lane 1 finished cycle 31 at 16:49:00Z, spent 16 min planning,
        # and claimed 0128 at 17:05:32Z for a 17:00:00Z deadline - 86 more minutes of Opus xhigh (builder,
        # reviewer, a merge-resolve builder) started after the owner's stop time. Work already claimed is
        # left to finish: lanes 2 and 4 landed tickets after the deadline that hour.
        if self.past_deadline():
            self.log("deadline reached while this cycle was starting; claiming nothing")
            return
        ticket = self.claim()
        if not ticket:
            self.log("no open ticket to claim; sleeping")
            time.sleep(300 if self.lane == 1 else 120)
            return
        tid = ticket.stem
        self.log(f"cycle {n}: {tid} (attempt {self.attempts(ticket) + 1})")
        self.board(f"lane {self.lane} building `{tid}` (attempt {self.attempts(ticket) + 1})")

        wt = self.home / "wt" / f"{n:05d}-{tid}"
        branch = f"forge/l{self.lane}-{n:05d}-{tid}"
        self.sh(f"git worktree add -q -b {branch} {wt} main", check=True)
        self.pr = ""
        self.last_model.clear()  # record() reads the builder that ran this cycle, not a previous one's fallback
        self.cycle_t0 = time.monotonic()
        try:
            builder = "builder_hard" if re.search(r"^difficulty:\s*hard", ticket.read_text(), re.M) else "builder"
            if self.attempts(ticket) >= 2:
                builder = "builder_hard"  # escalate after repeated failure
            gated = self.main_gated()
            # Red main: the builder's first job is to fix it, and without a floor it debugs the whole suite from
            # the failure text. The last gated tree bounds the suspects (Pi Dash's port: a red run after a merge
            # files one fix issue naming the merges since the last green run, bisected with the failing tests only).
            floor = "" if gated else self.last_gated()
            drift = self.ticket_drift(ticket)
            def bprompt() -> str:
                # Rendered per session: the repair pass starts after the gate and gets its own kill time.
                # The time is in the prompt because omp -p gives the agent no timing feedback mid-session
                # (arXiv 2610.10833: a budget the harness exposes is kept, one only stated is not).
                # shortcut: agent() reuses this render for a quota fallback, so a fallback after a long first session is told an earlier kill than its own; render KILL in _agent_once if mid-session builder fallbacks show up in forge.log.
                tm = self.cfg["roles"][builder].get("timeout_min", 60)
                kill = dt.datetime.now(UTC) + dt.timedelta(minutes=tm)
                return self.prompt("builder", TICKET=ticket.read_text(), TICKET_PATH=str(ticket.relative_to(self.repo)),
                                   KILL=kill.strftime("%Y-%m-%d %H:%M UTC"), TIMEOUT_MIN=str(tm), DRIFT=drift,
                                   START=dt.datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
                                   LOG=self.sh("git log --oneline -15", cwd=wt).stdout.strip(),
                                   GATE_START=(f"Skip the starting gate run: forge ran `{self.cfg.get('gate', './gate.sh')}` on this exact tree when it landed on main (`{gated}`), so a gate failure at the end comes from your change."
                                               if gated else
                                               f"Run the gate `{self.cfg.get('gate', './gate.sh')}` once to see the starting state. If it already fails on main, your first job is to make it pass again without weakening it."
                                               + (f" The tree the gate last passed is `{floor}` (`git log --oneline --first-parent {floor}..main` lists what landed on main since). Run the failing check alone at `{floor}` first (`git checkout -q {floor}`, the check, `git checkout -q -`): if it fails there too, the cause is not in that range, so do not bisect. If it passes there, run `git bisect start --first-parent main {floor}`, `git bisect run <that check>`, then `git bisect reset` before anything else, to find the main commit that broke it, and fix the code that commit changed." if floor else "")))
            rc, out = self.agent(builder, bprompt(), wt)
            why = self.attach(wt, branch)
            if why:
                return self.fail(ticket, f"{why}; not committed, not pushed.\n{out[-1500:]}")
            self.sh("git add -A && git commit -qm 'forge: builder work in progress' || true", cwd=wt)
            if not self.sh("git diff --stat main...HEAD", cwd=wt).stdout.strip():
                return self.fail(ticket, f"builder produced no diff (rc={rc}).\n{out[-1500:]}")
            bad = self.secrets(wt) + self.msg_secrets(wt)
            if bad:
                return self.fail(ticket, f"diff or commit message adds credential-shaped tokens {bad}; not pushed. Read keys from the environment or a file outside the tree; a fixture needs a value no issuer would mint, and a message that quotes a command's output must not carry one either.")
            self.pr = self.pr_open(wt, branch, ticket, builder)
            # Base is origin/main, not the lane's local main: the builder may bring main into its branch
            # during the session (reflex1 PRs #30/#55/#93/#100/#101/#103/#105 rebased onto it), and against a
            # local main still at the branch point every ticket another lane landed meanwhile reads as this
            # diff editing tickets/ - 7 of reflex1's 37 failures, 2 straight to blocked, none naming gate.sh.
            # The reviewer's diff below has the same base, so it is the branch's work and not another lane's.
            bad = self.touched_protected(wt, "origin/main")
            if bad:
                return self.fail(ticket, f"diff edits protected gate/ticket/harness-config paths {bad}; not allowed. Change the code, not the oracle or the files every session loads at start.")
            deps = self.unrequested_deps(wt, ticket.read_text())
            if deps:
                return self.fail(ticket, f"diff adds packages to Cargo.lock the ticket does not name and no named crate pulls in: {deps}. A new or bumped third-party crate needs the ticket to name it (builder rule on dependencies).")
            deps = self.vulnerable_deps(wt, ticket.read_text())
            if deps:
                return self.fail(ticket, f"diff adds or bumps Cargo.lock entries at a version with a public advisory: {deps}. Pin a fixed version (`cargo update -p <crate> --precise <version>`) or leave the crate at the version main has; only the ticket naming the advisory id accepts one.")
            deps = self.copyleft_deps(wt, ticket.read_text())
            if deps:
                return self.fail(ticket, f"diff adds Cargo.lock entries under a copyleft licence: {deps}. This project is not; use a permissively licensed crate or leave the dependency out; only the ticket naming the licence id accepts one.")
            deps = self.fresh_deps(wt, ticket.read_text())
            if deps:
                return self.fail(ticket, f"diff adds or bumps Cargo.lock entries at a release under {self.FRESH_DAYS} days old: {deps}. A compromised release is pulled before any advisory lists it; pin an older release (`cargo update -p <crate> --precise <version>`; crates.io lists versions with dates) or leave the crate at the version main has; only the ticket naming that exact version (`<crate> <version>`) accepts one.")
            bad = self.test_tampering(wt, ticket.read_text())
            if bad:
                return self.fail(ticket, f"diff skips, deletes or strips tests, or changes a reference fixture, the ticket does not name: {bad}. A test switched off, removed, left with fewer assertions, or added asserting nothing, and a fixture file changed or deleted, needs the ticket to say so (builder rule on tests); fix the code the test checks.")
            bad = self.lint_silencing(wt, ticket.read_text())
            if bad:
                return self.fail(ticket, f"diff switches off a gate lint the ticket does not name: {bad}. The gate runs `cargo fmt --check` and clippy at `-D warnings`; fix the code the lint names, or let the ticket name the lint (builder rule on the gate: make the code pass the checks, never the checks pass the code).")
            bad = self.instruction_rewrite(wt, ticket.read_text())
            if bad:
                return self.fail(ticket, f"diff rewrites an instruction file every later session loads instead of correcting it: {bad}. Correct the lines the code disagrees with and leave the rest (builder rule on a stale `AGENTS.md`); only the ticket naming the file accepts a rewrite.")
            bad = self.invisible_chars(wt)
            if bad:
                return self.fail(ticket, f"diff adds code points no reader sees (bidi controls, zero-width or tag characters) {bad}; not allowed. Text the reviewer cannot see is not reviewed; write it out or drop it.")
            bad = self.fetch_exec(wt, ticket.read_text())
            if bad:
                return self.fail(ticket, f"diff adds a line that fetches a script and runs it unread {bad}; not allowed. Check the file in or name the package (builder rule on dependencies); only the ticket naming the host accepts a bootstrap line.")
            ok, gout = self.gate(wt)
            # verdict visible, log collapsed: the review below it is what a reader opens the PR for (reflex1: 110 gate comments, median 2,751 chars)
            self.pr_comment(self.pr, f"<details><summary><b>gate: {'PASS' if ok else 'FAIL'}</b></summary>\n\n```\n{gout}\n```\n</details>")
            if not ok:
                # one repair pass before giving up. It is a fresh omp session (no resume), so it gets the
                # ticket as well as the gate output: spec beats test feedback for repair (arXiv 2610.28834).
                # It gets the builder prompt whole: the inline version carried none of its rules (credentials,
                # dependencies, files outside the worktree, the formatter), and never said that the branch's
                # commits are the earlier session's patch - the thing to fix, not to redo (conversational
                # repair keeps the failed patch next to its feedback so the next one is not the same patch).
                failed = self.sh("git rev-parse HEAD", cwd=wt).stdout.strip()
                # The must-change sentence is the measured half of the check below: asking for a revision without
                # it left 42.6% of 4,168 failing programs returned byte-identical, and the instruction alone moved
                # the structural-change rate 7.9-31.9 points (Kim, AI 7(10):392, 9,790 programs, six models).
                # The entry sentence: the earlier session wrote its PROGRESS.md entry (rule 22: each "Done when"
                # command with its key output line) before this gate run, so the branch carries a success receipt
                # for a tree the gate failed, and the repair reads it by rule 1. A receipt reporting success while
                # the effect is absent lowered whole-task success 45% to 28%; a truthful note beside the preserved
                # error raised recovery 51% to 66% where the agent's own cleaned-up history lowered it 50% to 44%
                # (arXiv 2611.14654, AgentCE-Bench and AppWorld, frozen mid-task, eight receiver models).
                # The probe sentence, for runtime failures only (a fmt, clippy or compile error names its fix): agents' patches pass the tests without fixing the cause (17-26% overfitting for open-process agents over 500 SWE-bench tasks, Ceka et al. PACMSE 2026; Opus 5.5 and Fable 5.2 each fixed the wrong file in 3 of 4 trials on one compiler bug, polybdenum 2026-11-17); a repair framework that reads runtime values at the suspected line raised correct fixes 51.3% over vanilla across five backbones (DebugRepair, arXiv 2604.19305).
                rc, out = self.agent(builder, f"Repair pass: an earlier session implemented the ticket on this branch (`git diff origin/main...HEAD` is its work; local `main` sits at the branch point) and `{self.cfg.get('gate', './gate.sh')}` failed on it; the output is at the end, so skip the starting gate run. Fix the code (never the gate or tests' expectations unless the ticket says so) until the gate passes, then commit. The tree must differ from the failed commit {failed[:12]} when you stop: a branch that comes back unchanged fails this attempt without a second gate run, so if the fix is not clear from the output below, read the code the failing check runs (not the check or its expected values) and change that rather than returning the same patch. When the failure is a test or a runtime check (a wrong value, a panic, a threshold missed), locate before you edit: the line it names is where the wrong value was noticed, often not where it arose. Put a probe (`dbg!`, `eprintln!`, an `assert!`) in the code the failing check runs (never in the check, its expected values or `gate.sh`), rerun only that check while you probe, and move the probe until it shows the wrong value; fix the code there, remove every probe before you commit, and name the line and the value you saw in your `PROGRESS.md` entry. A fmt, clippy or compile error names its own fix, and the sibling rule below still applies once you have the cause. The branch's `PROGRESS.md` entry for this ticket is that session's report, written before this gate run: a line in it that reads a check as passed or a number as measured is a claim the gate output below overrides, not the state of the tree. Leave that entry as it is and write this session's entry directly under it as its correction: the gate stage that failed, what you changed, and your own gate run after the change with its result, beside what the rules below ask of every entry; an entry rewritten to read as if the failure never happened leaves the reviewer and the next session worse off than the untouched one. Every rule below still holds.\n\n{bprompt()}\n\nGate output:\n{gout}", wt)
                why = self.attach(wt, branch)
                if why:
                    return self.fail(ticket, f"{why}; not committed, not pushed.\n{out[-1500:]}")
                self.sh("git add -A && git commit -qm 'forge: repair after gate' || true", cwd=wt)
                if self.sh("git rev-parse HEAD", cwd=wt).stdout.strip() == failed:
                    # The tree the gate just failed would be gated again for the same verdict (8-25 min on
                    # reflex1). Its one gate failure on record, PR #2, went this way: the repair session died on
                    # Codex's usage limit and the gate reran on the untouched branch. Unchanged-code resubmission
                    # is 28% of trace-less repair retries (arXiv 2611.09212); here it is the whole second gate run.
                    return self.fail(ticket, f"repair changed nothing (rc={rc}); gate not rerun.\n{gout}")
                bad = self.secrets(wt) + self.msg_secrets(wt)
                if bad:
                    return self.fail(ticket, f"the repair's diff or commit message adds credential-shaped tokens {bad}; not pushed. Read keys from the environment or a file outside the tree; a fixture needs a value no issuer would mint, and a message that quotes a command's output must not carry one either.")
                self.sh(f"git push -q origin {branch}", cwd=wt, timeout=120)
                # Check before the gate runs: a gate.sh the repair rewrote must not execute or post a PASS to the PR.
                bad = self.touched_protected(wt, "origin/main")
                if bad:
                    return self.fail(ticket, f"the repair edited protected gate/ticket/harness-config paths {bad}; not allowed. Change the code, not the oracle or the files every session loads at start.")
                deps = self.unrequested_deps(wt, ticket.read_text())
                if deps:
                    return self.fail(ticket, f"the repair added packages to Cargo.lock the ticket does not name and no named crate pulls in: {deps}. A new or bumped third-party crate needs the ticket to name it (builder rule on dependencies).")
                deps = self.vulnerable_deps(wt, ticket.read_text())
                if deps:
                    return self.fail(ticket, f"the repair pinned Cargo.lock entries at a version with a public advisory: {deps}. Pin a fixed version (`cargo update -p <crate> --precise <version>`) or leave the crate at the version main has; only the ticket naming the advisory id accepts one.")
                deps = self.copyleft_deps(wt, ticket.read_text())
                if deps:
                    return self.fail(ticket, f"the repair added Cargo.lock entries under a copyleft licence: {deps}. This project is not; use a permissively licensed crate or leave the dependency out; only the ticket naming the licence id accepts one.")
                deps = self.fresh_deps(wt, ticket.read_text())
                if deps:
                    return self.fail(ticket, f"the repair pinned Cargo.lock entries at a release under {self.FRESH_DAYS} days old: {deps}. A compromised release is pulled before any advisory lists it; pin an older release (`cargo update -p <crate> --precise <version>`; crates.io lists versions with dates) or leave the crate at the version main has; only the ticket naming that exact version (`<crate> <version>`) accepts one.")
                bad = self.test_tampering(wt, ticket.read_text())
                if bad:
                    return self.fail(ticket, f"the repair skipped, deleted or stripped tests, or changed a reference fixture, the ticket does not name: {bad}. A test switched off, removed, left with fewer assertions, or added asserting nothing, and a fixture file changed or deleted, needs the ticket to say so (builder rule on tests); fix the code the test checks.")
                bad = self.lint_silencing(wt, ticket.read_text())
                if bad:
                    return self.fail(ticket, f"the repair switched off a gate lint the ticket does not name: {bad}. The gate runs `cargo fmt --check` and clippy at `-D warnings`; fix the code the lint names, or let the ticket name the lint (builder rule on the gate: make the code pass the checks, never the checks pass the code).")
                bad = self.instruction_rewrite(wt, ticket.read_text())
                if bad:
                    return self.fail(ticket, f"the repair rewrites an instruction file every later session loads instead of correcting it: {bad}. Correct the lines the code disagrees with and leave the rest (builder rule on a stale `AGENTS.md`); only the ticket naming the file accepts a rewrite.")
                bad = self.invisible_chars(wt)
                if bad:
                    return self.fail(ticket, f"the repair adds code points no reader sees (bidi controls, zero-width or tag characters) {bad}; not allowed. Text the reviewer cannot see is not reviewed; write it out or drop it.")
                bad = self.fetch_exec(wt, ticket.read_text())
                if bad:
                    return self.fail(ticket, f"the repair adds a line that fetches a script and runs it unread {bad}; not allowed. Check the file in or name the package (builder rule on dependencies); only the ticket naming the host accepts a bootstrap line.")
                ok, gout = self.gate(wt)
                self.pr_comment(self.pr, f"<details><summary><b>gate after repair: {'PASS' if ok else 'FAIL'}</b></summary>\n\n```\n{gout}\n```\n</details>")
                if not ok:
                    return self.fail(ticket, f"gate still failing after repair.\n{gout}")
            # The commit whose diff the reviewer gets, read before its yolo session can move HEAD; land() rewrites it.
            reviewed = self.sh("git rev-parse HEAD", cwd=wt).stdout.strip()
            diff = self.sh("git diff origin/main...HEAD", cwd=wt).stdout
            self.reviewed = (reviewed, self.patch_lines(diff))
            # Reviewer comes from the other vendor than the model that actually built it (cross-family review).
            built_by = self.last_model.get(builder, self.cfg["roles"][builder]["model"])
            same = built_by.split("/")[0] == self.cfg["roles"]["reviewer"]["model"].split("/")[0]
            reviewer = "reviewer_alt" if same and "reviewer_alt" in self.cfg["roles"] else "reviewer"
            # A diff cut at 120 KB was handed over with nothing saying so, and a reviewer that cannot see the
            # cut reads a half-diff as the whole change (arXiv 2610.32110: tool output hiding its own limit
            # made verifiers accept wrong answers 90 of 90 times; stating the limit flipped all 90).
            # The --stat first: a reviewer handed one long diff reads it once and rates it as a whole, and that
            # read's quality collapses with size (arXiv 2606.15689: F1 0.66 on diffs under 10 lines, 0.04 over
            # 150; 47 of reflex1's 79 merged PRs are over 150). The prompt tells it to go file by file past that.
            order = self.home / "review.order"  # git takes the order from a file; fnmatch, `dir/` does not match, `dir/*` does
            order.write_text("\n".join(self.cfg.get("review_order", REVIEW_ORDER)) + "\n")
            stat = self.sh(f"git diff -O{shlex.quote(str(order))} --stat=1000 --stat-graph-width=40 origin/main...HEAD", cwd=wt).stdout
            # Cargo.lock stays in the stat and out of the body: `C` sorts before `src/`, so its hunks come first and
            # eat the cut (reflex1 0bf2f04: 47 of the first 120 KB, 1,631 of 2,300 lines; 20-58% of three of the
            # 12 merged lock-touching commits), and no reader needs them here - reviewer step 6 runs its own
            # `git diff ... -- Cargo.toml Cargo.lock`, unrequested_deps()/vulnerable_deps() parse the lock as TOML
            # (scalac, "filter generated files before review", 2026-11-12). `self.reviewed` above keeps the lock.
            body = self.sh(f"git diff -O{shlex.quote(str(order))} origin/main...HEAD -- . ':!Cargo.lock'", cwd=wt).stdout
            if " Cargo.lock " in stat:
                body = "[Cargo.lock's hunks are left out below; step 6 diffs it itself.]\n\n" + body
            shown = stat + "\n" + body[:120000] + ("" if len(body) <= 120000 else
                                                   f"\n\n[cut here: {len(body)} characters of diff, first 120000 shown, in the --stat's order. "
                                                   "Read every file from the last one shown to the end of the --stat with `git diff origin/main...HEAD -- <path>` before you decide.]")
            rprompt = self.prompt("reviewer", TICKET=self.unanchor(ticket.read_text()), DIFF=shown)
            rc, rout = self.agent(reviewer, rprompt, wt, timeout_min=30)
            verdict = re.findall(r"VERDICT:\s*(APPROVE|REJECT)", rout)
            if not verdict and (rc in (124, 127) or not rout.split("[stderr]")[0].strip()):
                # a review that ends with no verdict and no review is a harness failure, not a finding: the
                # timeout (4 of the first 22 reflex1 reviews), a session that never started (0065: E2BIG, rc 127),
                # a provider error that is not a quota refusal (0005 was one before the quota rule, rc 1), or a reply spent whole on thinking
                # (Fable 5.2 at xhigh and max returned nothing after 128K output tokens, Playcode 2026-11-09;
                # rc 0, empty stdout). Each cost the ticket a whole attempt as "reviewer did not approve". One
                # rerun; a prose review with no VERDICT line, whatever its rc, is still the reviewer's answer and fails as before.
                self.log(f"review of {tid} ended rc={rc} with no verdict; rerunning once")
                self.sh(f"git reset -q --hard {reviewed} && git clean -qfd", cwd=wt)
                rc, rout = self.agent(reviewer, rprompt, wt, timeout_min=30)
                verdict = re.findall(r"VERDICT:\s*(APPROVE|REJECT)", rout)
            review = rout.split("[stderr]")[0].strip()
            rev_by = self.last_model.get(reviewer, self.cfg["roles"][reviewer]["model"])
            # The pick above reads the *configured* reviewer model; a review role's fallback can land in the builder's vendor
            # (reflex1: reviewer_alt gpt-6-astra -> claude-fable-5-1). Name that where the verdict is read; the verdict is unchanged.
            kin = "" if rev_by.split("/")[0] != built_by.split("/")[0] else (
                f"\n\n**same-vendor review**: built by `{built_by}`, reviewed by `{rev_by}`, both from "
                f"`{rev_by.split('/')[0]}`. The cross-family check did not run.")
            self.pr_comment(self.pr, f"**review by `{rev_by}` of {reviewed}**{kin}\n\n{review[-12000:]}")
            # The reviewer may restore files from origin/main to run the diff's tests against the old code (step 3).
            # A leftover would stop the rebase in land(), and the conflict session's `git add -A` would commit it.
            # Reset to `reviewed`, not HEAD: a review session that committed moved HEAD, and the verdict is for
            # the tree the gate ran on (hivemill refuses a PASS whose sha is not the head it checked).
            self.sh(f"git reset -q --hard {reviewed} && git clean -qfd", cwd=wt)
            if not verdict or verdict[-1] != "APPROVE":
                # The whole review, not its tail: a REJECT's PASS/FAIL ledger (which "Done when" line failed, on what
                # input) sits at the head and the `Must change:` block at the end; the next attempt needs both. In
                # 3 of reflex1's 10 REJECT reviews the last 3,000 characters dropped all or all but one FAIL line. `review`
                # is the session's last 6,000 characters (every REJECT so far fit) with omp's `[stderr]` chatter off.
                # Before it, the builder's own PROGRESS.md entry: the branch is thrown away with the worktree, and that
                # entry is the only record of what the session tried and dropped (rule 24). A fresh session given the
                # code alone answered 11 of 20 "why is it this way" questions, 20 of 20 with the recorded decisions,
                # one run each (r/ClaudeCode 1y4cfan, 2026-11-24). Added lines only, 2,000 characters: the review stays whole.
                entry = "\n".join(ln[1:] for ln in self.sh("git diff origin/main...HEAD -- PROGRESS.md", cwd=wt).stdout.split("\n") if ln[:1] == "+" and not ln.startswith("+++"))
                own = f"The builder's own PROGRESS.md entry for this attempt (its claims, unchecked):\n{entry[:2000]}\n\n" if entry else ""
                return self.fail(ticket, f"reviewer did not approve.\n{own}{review or rout[-3000:]}")
            why = self.land(wt, branch, tid, builder)
            if why:
                return self.fail(ticket, why)
            done_note = f"Landed by {built_by}, approved by {rev_by}{' (same vendor, no cross-family check)' if kin else ''}." + (f" PR: {self.pr}" if self.pr else "")
            self.sync_main()
            self.set_status(ticket, "done", done_note)
            self.sh(f"git add {ticket} && git commit -qm 'forge: done {tid}'")
            self.push()
            self.state["merged"] += 1
            self.record(tid, "merged")
            self.log(f"cycle {n}: MERGED {tid}")
        except Exception as e:
            # fail() closes the PR on a rejected attempt; a cycle that dies anywhere else (gate timeout,
            # gh or git error, quota) left it open with no evidence on it. reflex1 PRs #12 and #27 are the
            # two `./gate.sh timed out after 1800 seconds` cycles, still open with no gate comment.
            if self.pr and self.gh(f"pr view {self.pr} --json state --jq .state") == "OPEN":
                self.pr_close(self.pr, f"cycle error: {type(e).__name__}: {e}")
            # The ledger held merged/retry/blocked only: reflex1's state.json has 122 entries and 0 for the 9
            # interrupted cycles its tickets' `## forge-recover` notes count (2 of them this in-process
            # TimeoutExpired), so every rate in `status` divided by the attempts that reached a verdict
            # (arXiv 2611.23678: a loop logging only finished trials left no record of 43 of 50; the paper's
            # ledger is written by the control plane, as here, not by the model).
            # shortcut: a process killed mid-cycle (systemd restart) records nothing; recover() knows the ticket
            # but not the claim time, so its entry would carry a wrong `secs`. Count `## forge-recover` for those.
            self.record(tid, "error", f"{type(e).__name__}: {str(e).partition(chr(10))[0][:200]}")
            raise
        finally:
            self.sh(f"git worktree remove --force {wt}")
            self.prune_target()
            # A failed attempt's branch stayed on origin forever: 42 of reflex1's 106 remote forge/ refs are not in
            # origin/main (the closed PR keeps the diff, and a retry opens a new branch). Checked before the local
            # branch goes. With PRs on, a branch already merged into local main is kept: land() leaves it on origin
            # when the merge commit did not reach origin/main.
            if not self.cfg.get("pull_requests", True) or self.sh(f"git merge-base --is-ancestor {branch} main").returncode != 0:
                self.sh(f"git push -q origin --delete {branch} 2>/dev/null || true", timeout=120)
            self.sh(f"git branch -D {branch}")
            self.save()
            self.board("between cycles")

    def prune_target(self) -> None:
        """Drop the workspace's own artifacts from this lane's target dir once its worktree is gone. A fresh
        worktree rebuilds them anyway (new file mtimes), and every ticket that changes the dependency graph
        leaves them under new hashes: 94 GB of dead 300 MB test binaries across four lanes in 20 h. Artifacts
        of crates.io dependencies keep their hashes and stay."""
        tdir = self.env.get("CARGO_TARGET_DIR")
        if not tdir:
            return
        r = self.sh("cargo metadata --format-version 1 --no-deps")
        if r.returncode or not r.stdout.strip():
            # Without the package list nothing matches and the prune deletes nothing. That was invisible
            # until disk_ok() started pruning to get a lane back over its floor: the lane then sleeps 15
            # minutes at a time with only "not starting a build" in the log, and the 25.2 GB of its own
            # dead test binaries stay where they are.
            self.log(f"prune: cargo metadata failed (rc={r.returncode}), nothing pruned: {r.stderr.strip()[-200:]}")
            return
        meta = json.loads(r.stdout)
        pkgs = {p["name"].replace("-", "_") for p in meta["packages"]}
        targets = {t["name"].replace("-", "_") for p in meta["packages"] for t in p["targets"]}
        for f in [*Path(tdir).glob("*/deps/*"), *Path(tdir).glob("*/examples/*")]:
            name = f.name.split(".")[0].rpartition("-")[0]  # libreflex_core-<hash>.rlib, http-<hash>, http-<hash>.d
            if f.is_file() and (name in targets or name.removeprefix("lib") in pkgs):
                f.unlink()

    def fail(self, ticket: Path, why: str) -> None:
        tid = ticket.stem
        head = why.splitlines()[0][:200]  # the PR line prefixed below is for the ticket note; the log wants the cause
        self.pr_close(getattr(self, "pr", ""), why)
        if getattr(self, "pr", ""):
            why = f"PR: {self.pr}\n{why}"
        self.sync_main()
        tries = self.attempts(ticket) + 1
        status = "blocked" if tries >= self.cfg.get("max_attempts", 3) else "retry"
        self.set_status(ticket, status, why[-9000:])  # room for a whole 6,000-character review, the builder's 2,000-character PROGRESS.md entry and the PR line
        self.sh(f"git add {ticket} && git commit -qm 'forge: {status} {tid}'")
        self.push()
        self.state["failed"] += 1
        self.record(tid, status, head)
        self.log(f"cycle {self.state['cycle']}: {status.upper()} {tid}: {head}")

    def record(self, tid: str, result: str, why: str = "") -> None:
        """One history entry per attempt. `model` is the builder that actually ran (its fallback after a
        quota refusal, not the configured one): arXiv 2610.37700 finds the saving in a planner-coder-reviewer
        pipeline is choosing the model per task, and the one tally that can show it here is merge rate per
        builder model, which the per-version tally hides when a lane falls back mid-day. `secs` is the wall
        time from claim to this entry: omp prints no token count, the lanes are plan-billed, and compute time
        is the usable proxy for cost when the meter is unreadable (arXiv 2610.39621); reflex1's 80 merges ran
        23 to 159 min (median 60) and only forge.log held that. `why` is the first line of a failed attempt's
        cause, the guard that ended it: status counts them per guard; a zero on the gate, reviewer, protected-path or dependency guards means
        the layer in front held, not that the guard can go. `meter` is every plan window's "% used" as
        quota_ok() read it at this cycle's start: the window is the bill the lanes actually pay, and a week's
        meter climb against its merges is the only test here of a vendor repricing it (drewhoover.com measured
        Fable's weekly meter at 1.8x per message between Oct 15 and Nov 5, 2026, with tokens per message flat)."""
        # `role` is builder or builder_hard (xhigh, 90 min, from attempt 3 or a `difficulty: hard` ticket): the
        # model row pools both effort levels, so whether the escalation earns its minutes shows nowhere else
        # (Gao and Peng, ICSE 2026, doi 10.1145/3744916.3773250: a turn cap at the baseline's 75th percentile cut
        # cost 24-68% at the same solve rate, and extending only the tasks that need it cut 12-24% more; this is the per-level number).
        role, model = next(((r, m) for r, m in self.last_model.items() if r.startswith("builder")), (None, None))
        self.state["history"] = (self.state["history"] + [{"cycle": self.state["cycle"], "ticket": tid, "result": result, "at": now(), "version": self.version, "harness": self.harness, "role": role, "model": model, "secs": int(time.monotonic() - self.cycle_t0), "meter": self.meter, "why": why}])[-200:]

    def steward(self) -> None:
        self.log("steward turn: PROGRESS.md + roadmap + learnings")
        base = self.sh("git rev-parse HEAD").stdout.strip()
        self.agent("steward", self.prompt("steward", STATE=self.status_text()), self.repo, timeout_min=30)
        self.state["steward_cycle"] = self.state["cycle"]
        steward = self.last_model.get("steward", "unknown")
        self.commit_docs("PROGRESS.md SCORE.md ROADMAP.md LEARNINGS.md README.md docs/assets tickets", f"forge: steward update (steward: {steward})", base)
        self.discard_strays("steward")
        self.push()

    def commit_docs(self, paths: str, msg: str, base: str) -> None:
        """Commit a role's doc edits. `git add -A a b c` is all-or-nothing: one path a project does not
        have and nothing at all is staged (the error went to /dev/null), so discard_strays threw the
        whole turn away. Stage the paths that exist; a path the role deleted outright is restored there.
        The staged text is pushed to main and to the public repo with no gate, no review and no diff a
        human reads, and every later builder reads PROGRESS.md, LEARNINGS.md and AGENTS.md as instructions
        (reviewer step 6), so the two checks a builder's branch passes before its first push run here too:
        a planner or steward turn that stages a credential-shaped token or a code point no reader sees is
        discarded whole, like a stray edit. Prose in the role prompts is not this check: instructions in a
        context file hold about two thirds of the time against 88.3% for the same constraints compiled into
        executable ones (ContextCov, arXiv 2603.00822)."""
        here = " ".join(p for p in paths.split() if (self.repo / p).exists())
        if here:
            self.sh(f"git add -A {here}")
        bad = self.secrets(self.repo, f"--cached {base}") + self.invisible_chars(self.repo, f"--cached {base}") + self.msg_secrets(self.repo, f"{base}..HEAD")
        if bad:
            self.log(f"{msg}: the turn's text carries credential-shaped or invisible characters, discarding: {bad}")
            self.sh(f"git reset -q --hard {base} && git clean -qfd")
            return
        if here:
            # The message now carries a model id from the config or omp's catalog, so quote it rather than
            # relying on the literal having no shell metacharacter in it.
            self.sh(f"git commit -qm {shlex.quote(msg)} || true")

    def discard_strays(self, role: str) -> None:
        """Planner and steward may only touch docs/tickets; drop anything else they changed on main."""
        stray = self.sh("git status --porcelain").stdout.strip()
        if stray:
            self.log(f"{role} left edits outside its paths, discarding: {stray.splitlines()[:5]}")
            self.sh("git reset -q --hard HEAD && git clean -qfd")

    def recover(self, all_lanes: bool = False, quota: bool = False) -> None:
        """After a crash or restart: this lane's in_progress tickets go back to retry (blocked once the
        interruptions reach max_attempts), their open PRs close with the reason, stale worktrees go.
        `all_lanes` (the supervisor at startup, when every lane is restarting) recovers every lane's tickets."""
        self.sync_main()
        self.sh("git worktree prune")
        # The dead cycle's PR stayed open: cycle()'s handler closes it only when the exception reaches it, and a killed
        # process never gets there (reflex1 #5 #8 #9 #31, all left by supervisor restarts).
        # Matched on the branch name cycle() gives, forge/l<lane>-<cycle>-<ticket>, so another lane's live cycle
        # is never touched.
        try:
            open_prs = json.loads(self.gh("pr list --state open --limit 100 --json number,headRefName") or "[]") if self.cfg.get("pull_requests", True) else []
        except ValueError:
            open_prs = []
        lane = r"\d+" if all_lanes else str(self.lane)
        if all_lanes:
            pat = r"^status:\s*in_progress(\s+lane=\d+)?\s*$"
        elif self.lane == 1:
            pat = r"^status:\s*in_progress(\s+lane=1)?\s*$"
        else:
            pat = rf"^status:\s*in_progress\s+lane={self.lane}\s*$"
        for p in sorted(self.tickets.glob("[!.]*.md")) if self.tickets.exists() else []:
            if re.search(pat, p.read_text(errors="replace")[:600], re.M):
                # A recovery is free because a restart between cycles is the loop's own doing. A ticket whose
                # cycle keeps dying collects free builder sessions that way: reflex1's 0012 took 6 cycles for
                # 3 counted attempts (two of its three recoveries followed `./gate.sh timed out after 1800
                # seconds`), about 4.6 lane-hours never charged. Past max_attempts interruptions the cause is
                # the ticket, not the restart, so it stops here instead of being claimed again.
                # shortcut: one counter for every interruption, so an owner restart
                # also spends one; resume with `status: open`. Split it per cause if that ever blocks real work.
                hits = p.read_text().count("## forge-recover ") + 1
                if not quota and hits >= self.cfg.get("max_attempts", 3):
                    self.set_status(p, "blocked", f"interrupted {hits} times mid-cycle without finishing an attempt "
                                    "(loop restart, crash or gate timeout), so the interruption is not incidental. "
                                    "Set `status: open` to queue it again, after a look at why its cycle does not finish.")
                    self.log(f"recovered {p.stem} -> blocked after {hits} interruptions")
                else:
                    self.set_status(p, "retry")
                    p.write_text(p.read_text() + (f"\n\n## forge-quota {now()}\nno model had quota; not counted as an attempt\n" if quota else f"\n\n## forge-recover {now()}\ninterrupted (loop restarted mid-cycle); not counted as an attempt\n"))
                    self.log(f"recovered {p.stem} -> retry")
                self.sh(f"git add {p} && git commit -qm 'forge: recover {p.stem} after restart'")
                for pr in open_prs:
                    if re.fullmatch(rf"forge/l{lane}-\d+-{re.escape(p.stem)}", pr["headRefName"]):
                        self.pr_close(str(pr["number"]), "interrupted: the cycle stopped before this attempt finished (loop restart, crash or cycle error); not counted as an attempt.")
                        self.sh(f"git push -q origin --delete {pr['headRefName']} 2>/dev/null || true", timeout=120)
        for wt in (self.home / "wt").glob("*") if (self.home / "wt").exists() else []:
            self.sh(f"git worktree remove --force {wt}; rm -rf {wt}")
        for b in self.sh("git branch --list 'forge/*'").stdout.split():
            self.sh(f"git branch -D {b}")
        self.push()
        self.prune_target()

    def run(self) -> None:
        """Supervisor: start one process per lane and keep them alive until the deadline.
        A lane exits 75 when forge.py changes on disk; it is restarted at once on the new code."""
        self.log(f"forge supervisor: {self.cfg['name']} with {self.lanes} lane(s)")
        self.recover(all_lanes=True)
        procs: dict[int, subprocess.Popen] = {}

        def start(k: int) -> None:
            procs[k] = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "lane",
                                         "--config", str(self.cfg_path), "--lane", str(k)])

        for k in range(1, self.lanes + 1):
            start(k)
            time.sleep(15)
        while procs:
            time.sleep(20)
            for k, p in list(procs.items()):
                rc = p.poll()
                if rc is None:
                    continue
                if rc == 0 and self.past_deadline():
                    del procs[k]
                    continue
                self.log(f"lane {k} exited rc={rc}; restarting")
                if rc != 75:
                    time.sleep(30)
                start(k)
        gpu = Path(__file__).with_name("gpu.py")
        if gpu.exists():
            self.sh(f"python3 {gpu} reap --all")
        self.log("all lanes finished at the deadline")

    def lane_loop(self) -> None:
        self.log(f"lane {self.lane} start: repo={self.repo}")
        self.recover()
        every = self.cfg.get("steward_every", 4)
        me = Path(__file__).resolve()
        born = me.stat().st_mtime
        while True:
            if me.stat().st_mtime != born:
                # forge.py was updated: exit between cycles; systemd restarts us on the new code.
                self.log("forge.py changed on disk; restarting between cycles to load it")
                self.save()
                sys.exit(75)
            if self.past_deadline():
                self.log("deadline reached")
                # Skip the closing turn when the scheduled one already ran on this cycle: no ticket
                # landed in between, so it would re-read the same tree for a second Fable session.
                if self.lane == 1 and self.state.get("steward_cycle") != self.state["cycle"]:
                    self.steward()
                return
            if not self.quota_ok() or not self.disk_ok():
                time.sleep(900)
                continue
            try:
                self.cycle()
                if self.lane == 1 and self.state["cycle"] % every == 0:
                    self.steward()
            except QuotaExhausted as e:
                self.log(f"quota: no model left for {e}; ticket back to the queue, sleeping 15 min")
                self.recover(quota=True)
                time.sleep(900)
            except Exception as e:  # keep the loop alive; record and move on
                head = str(e).partition("\n")[0][:500]  # first line only, as fail() does: the rest of a gate timeout is gate output, and this log tail is the steward's {STATE}
                self.log(f"cycle error: {type(e).__name__}: {head}")
                self.recover()
                # Circuit breaker (from Autonomous-Company): consecutive errors back off exponentially.
                self.errors = getattr(self, "errors", 0) + 1
                time.sleep(min(1800, 120 * 2 ** (self.errors - 1)))
            else:
                self.errors = 0
            self.save()

    def status(self) -> None:
        print(self.status_text())

    def status_text(self) -> str:
        """Every lane's totals, what is building, the last attempts and the per-version, per-model,
        per-attempt-number and per-guard tallies: the `status` command, and the loop state the steward reads
        (`self.state` is one lane's file; reflex1's lane 1 held 31 of the loop's 122 attempts, the steward
        never saw the other 91)."""
        states = self.all_states()
        out = [f"{self.cfg['name']}: {self.lanes} lane(s) · merged {sum(s.get('merged', 0) for s in states)} · failed {sum(s.get('failed', 0) for s in states)}"]
        busy = []
        for p in sorted(self.tickets.glob("[!.]*.md")):
            m = re.search(r"^status:\s*in_progress\s+lane=(\d+)", p.read_text(errors="replace")[:600], re.M)
            if m:
                busy.append(f"{p.stem} (lane {m.group(1)})")
        out.append(f"building: {', '.join(busy) or '-'}")
        out.append(f"open: {', '.join(p.stem for p in self.open_tickets()) or '-'}")
        for h in sorted((h for s in states for h in s.get("history", [])), key=lambda h: h["at"])[-8:]:
            out.append(f"  {h['at']} {h['ticket']}: {h['result']}")
        by_version: dict[str, list[int]] = {}
        for h in (h for s in states for h in s.get("history", [])):
            t = by_version.setdefault(f"{h.get('version', 'pre')} {h.get('harness', 'pre')}", [0, 0])
            t[0] += h["result"] == "merged"
            t[1] += 1
        out.append(f"merged/attempts per forge version + omp release (now {self.version} {self.harness}): " + ", ".join(f"{v} {rate_interval(m, n)}" for v, (m, n) in by_version.items()))
        by_model: dict[str, list[int]] = {}
        by_role: dict[str, list[int]] = {}
        for h in (h for s in states for h in s.get("history", [])):
            for t in (by_model.setdefault(h.get("model") or "pre", [0, 0, 0, 0]), by_role.setdefault(h.get("role") or "pre", [0, 0, 0, 0])):  # merged, attempts, secs of every attempt carrying it, merged among those
                t[0] += h["result"] == "merged"
                t[1] += 1
                if "secs" in h:
                    t[2] += h["secs"]
                    t[3] += h["result"] == "merged"
        # lane-minutes per merged ticket, failed attempts included (arXiv 2610.19345: compare models on resources per
        # completed task, not per call); entries written before `secs` existed count in the rate and not in the minutes
        def minutes(d: dict[str, list[int]]) -> str:
            return ", ".join(f"{v} {rate_interval(m, n)}" + (f" {secs // 60 // nm} min/merge" if nm else f" {secs // 60} min, 0 merges" if secs else "") for v, (m, n, secs, nm) in d.items())
        out.append("merged/attempts per builder model that ran, lane-minutes per merged ticket counting its failed attempts: " + minutes(by_model))
        # the same split by effort level: builder_hard runs xhigh for 90 min from attempt 3 and on `difficulty: hard`
        # tickets, and the model row pools it with the 75-min builder, so this is the row that says whether the
        # escalation merges more per lane-minute or only runs longer (`pre` is an entry written before `role` was recorded)
        out.append("merged/attempts per builder role (builder, builder_hard), lane-minutes per merged ticket: " + minutes(by_role))
        # the model tally split by ISO week: `version` and `harness` move only when forge or omp changes, so a
        # change on the provider's side under one model name (arXiv 2307.09009: GPT-4's code-generation
        # formatting errors rose between March and June 2023 under the same name) shows in no other row.
        # Same caveat again: different tickets per week, not a controlled comparison. Beside the rate, the median
        # lane-minutes per attempt: on LiveNerf's frozen panel a lower effort setting cut output tokens 26-62%
        # against 4-8 accuracy points, so the volume signal moves first; omp prints no token count and the lanes
        # are plan-billed, so wall time is the proxy forge has (entries without `secs` count in the rate only).
        by_week: dict[str, dict[str, list]] = {}
        for h in (h for s in states for h in s.get("history", [])):
            t = by_week.setdefault(h.get("model") or "pre", {}).setdefault(dt.date.fromisoformat(h["at"][:10]).strftime("%G-W%V"), [0, 0, []])
            t[0] += h["result"] == "merged"
            t[1] += 1
            if "secs" in h:
                t[2].append(h["secs"])
        out.append("merged/attempts per builder model per ISO week, median lane-minutes per attempt (a provider-side change under one model name shows here, not in the version row): "
                   + ("; ".join(f"{v} " + ", ".join(f"{wk} {rate_interval(m, n)}" + (f" {sorted(secs)[len(secs) // 2] // 60} min/attempt" if secs else "") for wk, (m, n, secs) in sorted(ws.items())) for v, ws in by_week.items()) or "-"))
        # Plan-window climb per merged ticket per ISO week: `meter` on each entry is every window's "% used" as
        # quota_ok() read it at that cycle's start, pooled across lanes in claim order (`at` minus `secs`: `at` is
        # stamped when the attempt ends, up to 159 min after the reading) because the windows are shared by all
        # of them. Climb is the sum of rises between consecutive readings of one window; a fall is
        # the window resetting, not spend. Between engineers, token spend explains little of output (the 90th
        # percentile of spend was 39 to 240 times the 10th among weeks with similar commit counts), while within
        # one engineer doubling spend went with about 10% more commits (arXiv 2611.13396, 404 JetBrains
        # engineers over 5 weeks), so this row is the loop against its own earlier weeks and against no one else.
        # shortcut: the windows are the owner's too, so the climb counts his sessions as well as the lanes';
        # split it only if forge ever gets a per-session token count (omp prints none for plan-billed runs).
        climb: dict[str, dict[str, float]] = {}
        last: dict[str, float] = {}
        merges: dict[str, int] = {}
        for h in sorted((h for s in states for h in s.get("history", [])), key=lambda h: dt.datetime.fromisoformat(h["at"].replace("Z", "+00:00")) - dt.timedelta(seconds=h.get("secs", 0))):
            wk = dt.date.fromisoformat(h["at"][:10]).strftime("%G-W%V")
            merges[wk] = merges.get(wk, 0) + (h["result"] == "merged")
            for k, pct in (h.get("meter") or {}).items():
                if k in last and pct > last[k]:
                    climb.setdefault(k, {})[wk] = climb.setdefault(k, {}).get(wk, 0.0) + pct - last[k]
                last[k] = pct
        out.append("plan-window climb per merged ticket per ISO week (the owner's own sessions burn the same windows): "
                   + ("; ".join(f"{k} " + ", ".join(f"{wk} +{c:.1f}% / {merges.get(wk, 0)} merged" + (f" = {c / merges[wk]:.1f}%/merge" if merges.get(wk) else "")
                                                    for wk, c in sorted(ws.items())) for k, ws in sorted(climb.items())) or "-"))
        # merged/attempts by the ticket's own attempt number, pooled across lanes (a retried ticket is claimed
        # by whichever lane is free): `cycle()` runs builder_hard from attempt 3, and from attempt 1 on a
        # `difficulty: hard` ticket, so no bucket is a single effort level.
        # shortcut: counted over the history kept (200 entries per lane, none before `history` existed, a renamed
        # ticket starts over), so a later attempt can read as #1; record attempts() on the entry if that matters.
        by_try: dict[int, list[int]] = {}
        by_first: dict[str, list[int]] = {}
        nth: dict[str, int] = {}
        for h in sorted((h for s in states for h in s.get("history", [])), key=lambda h: h["at"]):
            if h["result"] == "error":
                continue  # an interrupted cycle is not an attempt: attempts() reads the ticket's notes, where recover() writes `## forge-recover`, not a failure
            nth[h["ticket"]] = k = nth.get(h["ticket"], 0) + 1
            for t in [by_try.setdefault(k, [0, 0])] + ([by_first.setdefault(h.get("role") or "pre", [0, 0])] if k == 1 else []):
                t[0] += h["result"] == "merged"
                t[1] += 1
        out.append("merged/attempts by the ticket's attempt number (builder_hard from #3, and from #1 on difficulty: hard tickets): "
                   + (", ".join(f"#{k} {rate_interval(m, n)}" for k, (m, n) in sorted(by_try.items())) or "-"))
        # attempt #1 alone, split by role: builder_hard here is a ticket the planner labelled `difficulty: hard`
        # (no failure yet), so this row is the planner's label as a predictor, which the role row (pooled with
        # attempt-3 escalations) and the attempt row (pooled with normal tickets) both hide. Human difficulty
        # ratings align only weakly with what agents spend (arXiv 2604.22750), so the label is a guess until measured.
        out.append("merged/attempts at attempt #1 by builder role (builder_hard at #1 is a planner-labelled difficulty: hard ticket): "
                   + (", ".join(f"{v} {rate_interval(m, n)}" for v, (m, n) in sorted(by_first.items())) or "-"))
        # shortcut: a cause is keyed by its first three words ("builder produced no", "reviewer did not", "merge
        # conflict landing"), which every fail() message in this file keeps distinct; split into a `cause` argument
        # if two messages ever share a prefix. Entries written before `why` existed are not counted.
        by_why: dict[str, int] = {}
        for h in (h for s in states for h in s.get("history", []) if h.get("why")):
            k = " ".join(h["why"].split()[:3])
            by_why[k] = by_why.get(k, 0) + 1
        out.append("failed attempts per cause, the guard that ended them: " + (", ".join(f"{k} {n}" for k, n in sorted(by_why.items(), key=lambda kv: -kv[1])) or "-"))
        if self.log_file.exists():
            out.append("".join(self.log_file.read_text().splitlines(True)[-8:]))
        return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "lane", "once", "status", "steward"])
    ap.add_argument("--config", required=True, type=Path)
    ap.add_argument("--lane", type=int, default=1)
    a = ap.parse_args()
    f = Forge(a.config.expanduser(), a.lane)
    {"run": f.run, "lane": f.lane_loop, "once": f.cycle, "status": f.status, "steward": f.steward}[a.cmd]()
    if a.cmd == "once":
        f.save()


if __name__ == "__main__":
    main()
