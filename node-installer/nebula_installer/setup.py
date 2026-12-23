"""`nebula-install setup`: scan this machine, let its owner choose what to install, then join, configure and install in one go.

Interactive by default (asks before installing anything). Unattended with --unattended: every answer comes from flags, the --config
file and environment variables, nothing is asked, and a missing answer stops setup with exit code 3 before anything is changed.

Exit codes: 0 done, 1 an install step failed, 2 bad flags or config, 3 an answer is missing in unattended mode, 4 the person said no."""
from __future__ import annotations

import argparse
import os
import secrets
import getpass
import json
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import consent, features as featmod, hwscan, linkworker, models, platformx, portal
from .engine import Held, apply
from .executor import Context
from .governance import audit
from .manifest import ManifestError, load_components
from .nodeconfig import ConfigError, NodeConfig, ShareLimits, load_config, read_secret, suggested_limits, validate_share
from .nodesteps import authkey_path, ollama_exe
from .planner import plan as make_plan
from .secretsgen import write_private_file
from .shareproxy import read_token, write_limits, write_token
from .state import State

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_NEEDS_INPUT, EXIT_DECLINED = 0, 1, 2, 3, 4


@dataclass
class Answers:
    """Everything setup needs, however it was collected (wizard, prompts or flags)."""
    features: list[str]
    limits: ShareLimits
    portal: str = ""
    relay: str = ""  # Nebula Link relay; empty = the one built into this installer
    node_id: str = ""
    enroll_code: str = ""
    share_token: str = ""
    tailscale_auth_key: str = ""
    accepted_terms: list[str] = field(default_factory=list)
    accept_all_terms: bool = False  # --accept-package-agreements / config: accept for every chosen feature, including ones pulled in as needs
    update_mode: str = ""  # prompt / silent / off; empty leaves the machine's setting (default prompt)
    local_only: bool = False  # local use only: no enrollment, dashboard, Tailscale, sharing or link (issue #470)


@dataclass
class Prepared:
    report: dict[str, Any]
    choices: list[featmod.Choice]
    answers: Answers
    components: list[str]
    missing: list[str]
    notes: list[str]


def scan_and_choices(root: Path, run=subprocess.run) -> tuple[dict[str, Any], list[featmod.Choice]]:
    report = hwscan.scan(run=run)
    feats = featmod.load_features(root / "features" / "node-features.json")
    return report, featmod.evaluate(feats, report)


def _node_json(state_dir: Path) -> dict[str, Any]:
    try:
        return json.loads((Path(state_dir) / "node.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def enrolled_portal(state_dir: Path) -> str:
    return str(_node_json(state_dir).get("portal", ""))


def prepare(report: dict[str, Any], choices: list[featmod.Choice], answers: Answers, state_dir: Path) -> Prepared:
    """Check the answers against this machine. Changes nothing. `missing` lists what must still be supplied."""
    feature_ids, errors = featmod.resolve(choices, answers.features, local_only=answers.local_only)
    if errors:
        raise ConfigError("; ".join(errors))
    answers.features = feature_ids
    by_id = {c.feature.id: c for c in choices}
    if answers.accept_all_terms:
        answers.accepted_terms = sorted({*answers.accepted_terms, *(f for f in feature_ids if by_id[f].feature.accepts_terms)})
    missing, notes = [], []
    have_portal = enrolled_portal(state_dir)
    if answers.local_only:
        if have_portal:
            raise ConfigError(f"this PC is already enrolled with {have_portal}; --local-only does not unenroll it")
        notes.append("local only: this PC does not join Nebula Command, share compute or connect out; run setup again without --local-only to join later")
    elif not have_portal:
        answers.portal = answers.portal or os.environ.get("NEBULA_PORTAL", "") or portal.DEFAULT_PORTAL
        if answers.portal:
            portal.check_portal_url(answers.portal)
        else:
            missing.append("portal")
        if not answers.enroll_code:
            notes.append("no enrollment code: this PC sends a join request and the owner approves it in the dashboard")
    elif answers.enroll_code:
        notes.append(f"already enrolled with {have_portal}; the enrollment code is not needed and will not be used")
    for fid in feature_ids:
        c = by_id[fid]
        if c.feature.accepts_terms and not c.already_present and fid not in answers.accepted_terms:
            missing.append(f"accept_terms:{fid}")
    if "link" in feature_ids:
        answers.relay = answers.relay or os.environ.get("NEBULA_LINK_RELAY", "") or str(_node_json(state_dir).get("relay", ""))
        if answers.relay:
            portal.check_portal_url(answers.relay, "relay URL")
        elif not linkworker.DEFAULT_RELAY:
            missing.append("relay")
    if "share" in feature_ids and not answers.share_token and len(read_token(state_dir)) < 24:
        answers.share_token = secrets.token_urlsafe(32)  # made here, kept private on this PC; nobody has to copy one around
        notes.append("a share token was generated for this PC")
    if answers.share_token and len(answers.share_token) < 24:
        raise ConfigError("the share token is too short: copy the whole token from the network's owner")
    tailnet_ip = report.get("network", {}).get("tailscale_ip", "")
    if "tailnet" in feature_ids:
        if tailnet_ip:
            notes.append(f"this machine is already on a tailnet ({tailnet_ip}); setup leaves Tailscale as it is")
        elif not answers.tailscale_auth_key:
            missing.append("tailscale_auth_key")
    if "share" in feature_ids:
        if answers.limits.max_vram_mb <= 0:
            raise ConfigError("sharing needs a GPU memory cap above 0 (share.max_vram_mb)")
        gpu = hwscan.best_gpu(report)
        if gpu and gpu.get("vram_exact") and answers.limits.max_vram_mb > gpu["vram_total_mb"]:
            raise ConfigError(f"share.max_vram_mb {answers.limits.max_vram_mb} is more than this GPU has ({gpu['vram_total_mb']} MB)")
    components = featmod.components_for(choices, feature_ids)
    return Prepared(report, choices, answers, components, missing, notes)


def plan_lines(prep: Prepared) -> list[str]:
    by_id = {c.feature.id: c for c in prep.choices}
    lines = ["Will set up:"]
    for fid in prep.answers.features:
        c = by_id[fid]
        extra = " (already installed; checked only)" if c.already_present else ""
        lines.append(f"  - {c.feature.title}{extra}")
    if "share" in prep.answers.features:
        lim = prep.answers.limits
        lines.append(f"Sharing limits: models up to {lim.max_vram_mb // 1024} GB, {lim.max_parallel_jobs} request(s) at a time, "
                     f"context up to {lim.max_ctx} tokens, {'pauses while you use the PC' if lim.pause_when_busy else 'does not pause when busy'}"
                     + (f", hours: {', '.join(s['days'] + ' ' + s['start'] + '-' + s['end'] for s in lim.schedule)}" if lim.schedule else ", any time"))
    skipped = [c.feature.title for c in prep.choices if c.feature.id not in prep.answers.features]
    if skipped:
        lines.append("Not installing: " + ", ".join(skipped))
    lines += [f"Note: {n}" for n in prep.notes]
    return lines


def execute(prep: Prepared, state_dir: Path, components_dir: Path, ctx: Context, enroll: Callable[[Answers], int],
            log: Callable[[str], None] = print, pull_models: Callable[[ShareLimits, dict[str, Any]], list[str]] | None = None) -> int:
    """Write consent, limits and one-time secrets, enroll, then install the chosen components. Secrets are never logged."""
    a = prep.answers
    state_dir.mkdir(parents=True, exist_ok=True)
    platformx.restrict_to_owner(state_dir)
    consent.save(state_dir, a.features, prep.components, asdict(a.limits), a.accepted_terms, local_only=a.local_only)
    log("saved what you chose (only these can ever be installed here by the network)")
    if a.update_mode:
        from . import updater
        updater.save_settings(state_dir, mode=a.update_mode)
        log({"silent": "updates will install without asking", "prompt": "you'll be asked before each update",
             "off": "automatic update checks are off"}[a.update_mode])
    if "share" in a.features:
        write_limits(state_dir, a.limits)
        if a.share_token:
            write_token(state_dir, a.share_token)
        log("saved the sharing limits and the share token")
    if a.tailscale_auth_key:
        write_private_file(authkey_path(state_dir), a.tailscale_auth_key + "\n")
    if a.relay:
        write_private_file(state_dir / "node.json", json.dumps({**_node_json(state_dir), "relay": a.relay.rstrip("/")}, indent=2, sort_keys=True) + "\n")
    if a.local_only:
        log("local only: not enrolling with any dashboard")
    elif not enrolled_portal(state_dir):
        log("enrolling with the dashboard...")
        rc = enroll(a)
        if rc != 0:
            authkey_path(state_dir).unlink(missing_ok=True)
            log("enrollment failed: nothing else was installed")
            return EXIT_FAILED
    comps = load_components(components_dir)
    state = State(state_dir)
    actions = make_plan(comps, state, prep.components, [], system=platformx.system())
    with state:
        try:
            results = apply(comps, state, actions, ctx)
        except Held as exc:
            log(f"held: {exc}")
            return EXIT_FAILED
    failed = [r for r in results if not r["ok"]]
    for r in results:
        log(f"  {'ok    ' if r['ok'] else 'FAILED'} {r['component']} ({r['kind']}){': ' + r['error'] if not r['ok'] else ''}")
    authkey_path(state_dir).unlink(missing_ok=True)
    if failed:
        return EXIT_FAILED
    if "models" in a.features and pull_models:
        for line in pull_models(a.limits, prep.report):
            log(line)
    audit(state_dir, "setup", features=a.features, components=prep.components)
    return EXIT_OK


def pull_recommended(root: Path, run=subprocess.run) -> Callable[[ShareLimits, dict[str, Any]], list[str]]:
    def pull(limits: ShareLimits, report: dict[str, Any]) -> list[str]:
        gpu = hwscan.best_gpu(report)
        vram = int(gpu["vram_total_mb"]) if gpu else 0
        cap = min(vram, limits.max_vram_mb) if limits.max_vram_mb else vram
        wanted = models.select(models.load_models(root / "models" / "models.json"), cap)
        exe = ollama_exe()
        if not exe:
            return ["models: Ollama is not installed; run Nebula node setup again and tick the local AI runtime"]
        from .nodesteps import ensure_ollama_running
        out = [f"models: {ensure_ollama_running()}"]
        for m in models.plan_models(wanted, models.installed_tags()):
            if m["action"] == "pull":
                rc = run([exe, "pull", m["tag"]], check=False).returncode
                out.append(f"models: {'pulled' if rc == 0 else 'could not pull'} {m['tag']}")
            elif m["action"] == "noop":
                out.append(f"models: {m['tag']} already present")
            else:
                out.append(f"models: skipped {m['tag']} ({m['reason']}); run `nebula-node models --apply` once Ollama is running")
        return out if len(out) > 1 else out + ["models: none of the listed models fit the GPU memory you chose to share"]
    return pull


# ---- CLI ----------------------------------------------------------------------------------------------------------------------

def collect(args: argparse.Namespace, report: dict[str, Any], choices: list[featmod.Choice]) -> Answers:
    cfg = load_config(Path(args.config)) if args.config else NodeConfig()
    local_only = bool(getattr(args, "local_only", False))
    selected = featmod.local_defaults(choices) if local_only else featmod.defaults(choices)
    if cfg.features is not None:
        selected = list(cfg.features)
    if args.features:
        selected = [f.strip() for f in args.features.split(",") if f.strip()]
    for fid in (args.without or "").split(","):
        if fid.strip() in selected:
            selected.remove(fid.strip())
    share_raw = dict(cfg.share)
    for key in ("max_vram_mb", "max_parallel_jobs", "max_ctx", "busy_gpu_util_pct"):
        value = getattr(args, key, None)
        if value is not None:
            share_raw[key] = value
    if args.allowed_models:
        share_raw["allowed_models"] = [m.strip() for m in args.allowed_models.split(",") if m.strip()]
    if args.no_pause_when_busy:
        share_raw["pause_when_busy"] = False
    limits = validate_share(share_raw, suggested_limits(report))
    accept = args.accept_package_agreements or cfg.accept_package_agreements
    return Answers(features=selected, limits=limits, portal=args.portal or cfg.portal, relay=args.relay or cfg.relay, node_id=args.node_id or cfg.node_id,
                   enroll_code=read_secret("enroll_code", cfg, file_arg=args.enroll_code_file),
                   share_token=read_secret("share_token", cfg, file_arg=args.share_token_file),
                   tailscale_auth_key=read_secret("tailscale_auth_key", cfg, file_arg=args.tailscale_auth_key_file),
                   accept_all_terms=accept, update_mode=args.update_mode or cfg.updates, local_only=local_only)


MISSING_HELP = {
    "portal": "the dashboard address: --portal URL (or \"portal\" in the config)",
    "relay": "the Nebula Link relay address: --relay URL (or \"relay\" in the config), or leave the link out with --without link",
    "enroll_code": "the one-time enrollment code: NEBULA_ENROLL_CODE or --enroll-code-file",
    "share_token": "the share token, in NEBULA_SHARE_TOKEN or --share-token-file",
    "tailscale_auth_key": "the Tailscale auth key: NEBULA_TS_AUTHKEY or --tailscale-auth-key-file (or sign in to Tailscale first)",
}


def _ask_missing(prep: Prepared, choices: list[featmod.Choice], ask: Callable[[str], str], ask_secret: Callable[[str], str]) -> None:
    a = prep.answers
    by_id = {c.feature.id: c for c in choices}
    for item in list(prep.missing):
        if item.startswith("accept_terms:"):
            fid = item.split(":", 1)[1]
            if fid not in a.features:
                continue  # dropped because something it needed was declined
            if ask(f"'{by_id[fid].feature.title}' installs {by_id[fid].feature.accepts_terms} and accepts its terms. Accept? [y/N] ").strip().lower() in ("y", "yes"):
                a.accepted_terms.append(fid)
            else:
                dropped = {fid}
                changed = True
                while changed:  # also drop what needs the declined feature
                    more = {f for f in a.features if f not in dropped and dropped & set(by_id[f].feature.needs)}
                    changed = bool(more)
                    dropped |= more
                a.features = [f for f in a.features if f not in dropped]
                print("Leaving out: " + ", ".join(by_id[f].feature.title for f in a.features + sorted(dropped) if f in dropped))
        elif item == "portal":
            a.portal = ask("Dashboard address (from the network's owner): ").strip()
        elif item == "relay":
            a.relay = ask("Nebula Link relay address (from the network's owner): ").strip()
        elif item == "enroll_code":
            a.enroll_code = ask_secret("One-time enrollment code: ").strip()
        elif item == "share_token":
            a.share_token = ask_secret("Share token: ").strip()
        elif item == "tailscale_auth_key":
            a.tailscale_auth_key = ask_secret("Tailscale auth key (leave empty to sign in to Tailscale yourself first): ").strip()


def run_cli(args: argparse.Namespace, root: Path, ctx_factory: Callable[[str], Context], enroll: Callable[[Answers], int],
            ask: Callable[[str], str] = input, ask_secret: Callable[[str], str] = getpass.getpass) -> int:
    state_dir = Path(args.state_dir)
    try:
        report, choices = scan_and_choices(root)
        if args.list_features:
            print(json.dumps({"machine": report, "features": [c.as_dict() for c in choices]}, indent=2) if args.json else
                  "\n".join(hwscan.summary_lines(report) + [""] + [f"{'[x]' if c.default else '[ ]'} {c.feature.id:<13} {c.feature.title}"
                                                                    + ("" if c.can_install else f"  -- {c.reason}") for c in choices]))
            return EXIT_OK
        answers = collect(args, report, choices)
        prep = prepare(report, choices, answers, state_dir)
        if prep.missing and not args.unattended:
            _ask_missing(prep, choices, ask, ask_secret)
            prep = prepare(report, choices, prep.answers, state_dir)
    except (ConfigError, portal.PortalError, ManifestError, featmod.FeatureError) as exc:
        print(f"setup: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for line in hwscan.summary_lines(report) + [""] + plan_lines(prep):
        print(line)
    if prep.missing:
        print("setup: missing answers, nothing was changed:", file=sys.stderr)
        for item in prep.missing:
            label = f"accept {item.split(':', 1)[1]}'s package terms: --accept-package-agreements" if item.startswith("accept_terms:") else MISSING_HELP.get(item, item)
            print(f"  - {label}", file=sys.stderr)
        return EXIT_NEEDS_INPUT
    if args.dry_run:
        print("dry run: nothing was changed")
        return EXIT_OK
    if not (args.unattended or args.yes) and ask("Go ahead? [y/N] ").strip().lower() not in ("y", "yes"):
        print("nothing was changed")
        return EXIT_DECLINED
    ctx = ctx_factory(prep.answers.node_id)
    rc = execute(prep, state_dir, Path(args.components_dir), ctx, enroll, pull_models=pull_recommended(root))
    result = {"ok": rc == EXIT_OK, "exit_code": rc, "features": prep.answers.features, "components": prep.components,
              "finished": datetime.now(timezone.utc).replace(microsecond=0).isoformat()}
    try:
        (state_dir / "setup-result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass
    print("setup finished" if rc == EXIT_OK else "setup stopped: see the lines above", file=sys.stderr if rc else sys.stdout)
    return rc


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="JSON answers file (format: the installer's contributor guide); holds no secrets")
    p.add_argument("--unattended", action="store_true", help="ask nothing; stop with exit code 3 if an answer is missing")
    p.add_argument("--yes", "-y", action="store_true", help="skip the final 'Go ahead?' question")
    p.add_argument("--dry-run", action="store_true", help="scan and show the plan only")
    p.add_argument("--list-features", action="store_true", help="scan and list what can be installed here")
    p.add_argument("--json", action="store_true", help="with --list-features: machine-readable output")
    p.add_argument("--portal", help="dashboard URL")
    p.add_argument("--relay", help="Nebula Link relay URL (default: the one built into this installer, if any)")
    p.add_argument("--features", help="comma-separated feature ids (default: what suits this machine)")
    p.add_argument("--without", help="comma-separated feature ids to leave out of the defaults")
    p.add_argument("--accept-package-agreements", action="store_true", help="accept the terms of third-party packages the chosen features install (Tailscale, Ollama)")
    p.add_argument("--enroll-code-file")
    p.add_argument("--share-token-file")
    p.add_argument("--tailscale-auth-key-file")
    p.add_argument("--max-vram-mb", dest="max_vram_mb", type=int)
    p.add_argument("--max-parallel-jobs", dest="max_parallel_jobs", type=int)
    p.add_argument("--max-ctx", dest="max_ctx", type=int)
    p.add_argument("--busy-gpu-util-pct", dest="busy_gpu_util_pct", type=int)
    p.add_argument("--allowed-models", help="comma-separated model names the network may use (default: any that fits)")
    p.add_argument("--no-pause-when-busy", action="store_true")
    p.add_argument("--local-only", action="store_true",
                   help="use this PC on its own: no enrollment, dashboard, Tailscale, sharing or link (you can join later)")
    p.add_argument("--update-mode", choices=["prompt", "silent", "off"], help="updates of this program: ask first (default), silent or off")
