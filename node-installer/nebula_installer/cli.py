"""nebula-install: plan, apply and sync a node. Reads are always safe; writes need `apply`; removals need --allow-high."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import platform
import re
import sys
from pathlib import Path

from . import __version__, consent, doctor, hwscan, jobs, models, platformx, portal
from .engine import Held, apply
from .executor import Context
from .governance import audit
from .manifest import ManifestError, load_components, order
from .planner import plan as make_plan
from .preflight import run_preflight
from .secretsgen import ensure_env, fingerprint, write_private_file
from .state import State, StateLocked

HERE = Path(__file__).resolve().parent
if platformx.frozen():  # packaged build: data files sit under the bundle at deploy/installer/...
    REPO = platformx.bundle_root()
    ROOT = REPO / "deploy" / "installer"
else:
    ROOT = HERE.parent  # the folder holding components/, features/ and models/
    REPO = ROOT.parent.parent
DEFAULT_STATE = platformx.default_state_dir()
# Same rule as the dashboard's enrollment validation (NODE_ID_RE + RESERVED_NODE_IDS).
NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")
RESERVED_NODE_IDS = {"enroll", "installer", "enrollment-codes", "register", "heartbeat"}
IDENTITY_KEYS = ["NEBULA_NODE_TOKEN", "NEBULA_NODE_SIGNING_KEY"]


def _csv(value: str | None) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()] if value else []


def _load(args: argparse.Namespace):
    return load_components(Path(args.components_dir)), State(Path(args.state_dir))


def _show_plan(actions) -> None:
    for a in actions:
        print(f"  {a.kind:<7} {a.component:<22} risk={a.risk:<6} {a.reason}")


def _ctx(args: argparse.Namespace, dry_run: bool) -> Context:
    return Context(vars={"state_dir": str(args.state_dir), "repo": str(REPO), "node_id": args.node_id or platform.node(), "home": str(Path.home()),
                         "platform": platformx.system()},
                   dry_run=dry_run, self_cmd=platformx.self_command())


def _read_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                env[k.strip()] = v
    return env


def _ensure_identity(state_dir: Path, node_id: str) -> dict[str, str]:
    """Create (or complete) {state_dir}/node.env. Existing values are never rotated. Returns {key: fingerprint}."""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    return ensure_env(state_dir / "node.env", IDENTITY_KEYS, {"NEBULA_NODE_ID": node_id})


def _config_path(state_dir: Path) -> Path:
    return Path(state_dir) / "node.json"


def _load_config(state_dir: Path) -> dict:
    try:
        return json.loads(_config_path(state_dir).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _save_config(state_dir: Path, **values: str) -> None:
    write_private_file(_config_path(state_dir), json.dumps({**_load_config(state_dir), **values}, indent=2, sort_keys=True) + "\n")


def valid_node_id(node_id: str) -> bool:
    return bool(NODE_ID_RE.match(node_id)) and node_id.lower() not in RESERVED_NODE_IDS


def cmd_init(args: argparse.Namespace) -> int:
    """Create the node identity: a bearer token for the portal and a signing key for desired states. Prints fingerprints only."""
    state_dir = Path(args.state_dir)
    fps = _ensure_identity(state_dir, args.node_id or platform.node())
    print(f"node identity in {state_dir / 'node.env'} (0600)")
    for key, fp in sorted(fps.items()):
        print(f"  {key}: fingerprint {fp}")
    print("Enroll it with the portal: `nebula-install enroll --portal URL --code CODE` (the code comes from the dashboard's Add node).")
    return 0


def _facts() -> dict:
    """Hardware summary sent at enrollment so the owner can recognise the machine. Best effort: a failure sends nothing."""
    try:
        prof = hwscan.scan() if platformx.is_windows() else doctor.profile()  # doctor reads /proc, which Windows lacks
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    gpus = prof.get("gpus") or []
    facts = {"ram_mb": int(prof.get("ram_mb", 0)), "disk_free_mb": int(prof.get("disk_free_mb", 0)), "vram_mb": max((int(g["vram_total_mb"]) for g in gpus), default=0)}
    if gpus:
        facts["gpu"] = ", ".join(str(g["name"]) for g in gpus)[:128]
    facts["os"] = platformx.system()  # lets the dashboard's install hub offer only what runs on this system
    return facts


def cmd_enroll(args: argparse.Namespace) -> int:
    """Register this node with the portal using a one-time code. Sends the token and signing key (over https or the tailnet only),
    prints fingerprints only, and saves the portal URL so `sync` needs no --portal."""
    state_dir = Path(args.state_dir)
    if not args.portal:
        print("no dashboard address: pass --portal URL (ask the network's owner)", file=sys.stderr)
        return 2
    portal.check_portal_url(args.portal)  # before anything is created or sent
    env_path = state_dir / "node.env"
    existing = _read_env(env_path).get("NEBULA_NODE_ID", "").strip()
    if existing and args.node_id and args.node_id != existing:
        print(f"{env_path} already names this node '{existing}'; drop --node-id or use a different --state-dir", file=sys.stderr)
        return 2
    node_id = existing or args.node_id or platform.node()
    if not valid_node_id(node_id):
        print(f"node id '{node_id}' is not usable (1-63 letters, digits, '.', '_' or '-'; not a reserved name): pass --node-id", file=sys.stderr)
        return 2
    _ensure_identity(state_dir, node_id)
    env = _read_env(env_path)
    if any(not env.get(k, "").strip() for k in IDENTITY_KEYS):
        print(f"{env_path} is missing the token or signing key", file=sys.stderr)
        return 2
    token, key = env["NEBULA_NODE_TOKEN"], env["NEBULA_NODE_SIGNING_KEY"]
    body = {"code": args.code or None, "node_id": node_id, "token": token, "signing_key": key, "installer_version": __version__,
            "hostname": platform.node(), "facts": getattr(args, "facts", None) or _facts()}
    try:
        answer = portal.enroll(args.portal, body)
    except portal.PortalError as exc:
        print(f"enroll refused: {exc}", file=sys.stderr)
        return 2
    got = answer.get("fingerprints") or {}
    if got.get("token") != fingerprint(token) or got.get("signing_key") != fingerprint(key):
        print("the portal echoed fingerprints that do not match this node's keys: not trusting this enrollment", file=sys.stderr)
        return 2
    _save_config(state_dir, portal=args.portal.rstrip("/"))
    audit(state_dir, "enroll", node_id=node_id, portal=args.portal.rstrip("/"))
    print(f"node id: {node_id}")
    print(f"  token fingerprint:       {fingerprint(token)}")
    print(f"  signing key fingerprint: {fingerprint(key)}")
    print(f"status: {answer.get('status', 'pending')}: waiting for owner approval in the dashboard (Fleet Nodes > Installer nodes).")
    print("Check that the dashboard shows the same fingerprints and approve it. Once approved, this PC starts serving by itself; "
          f"`{self_command()} sync` applies the dashboard's choices right away.")
    return 0


def self_command() -> str:
    """How to call this program from a terminal: the packaged exe by its full path (its folder isn't on PATH), else nebula-install."""
    if platformx.frozen():
        return subprocess.list2cmdline([sys.executable]) if " " not in sys.executable else f'& "{sys.executable}"'
    return "nebula-install"


def cmd_doctor(args: argparse.Namespace) -> int:
    prof = doctor.profile()
    vram = max((g["vram_total_mb"] for g in prof["gpus"]), default=0)
    wanted = models.select(models.load_models(ROOT / "models" / "models.json"), vram)
    print(json.dumps({"hardware": prof, "recommended_models": [m.tag for m in wanted]}, indent=2))
    if args.bench:
        for m in wanted:
            try:
                print(json.dumps(doctor.bench_ollama(m.tag)))
            except OSError as exc:
                print(f"bench {m.tag}: skipped ({exc.__class__.__name__}); is Ollama running?")
    return 0


def cmd_preflight(args: argparse.Namespace) -> int:
    comps, state = _load(args)
    wanted = _csv(args.components) or list(state.components)
    checks = run_preflight([comps[c] for c in order(comps, wanted)], set(state.components), Path(args.state_dir))
    for c in checks:
        print(f"  {'ok  ' if c.ok else 'FAIL'} {c.name} {c.detail}")
    return 0 if all(c.ok for c in checks) else 1


def cmd_plan(args: argparse.Namespace) -> int:
    comps, state = _load(args)
    actions = make_plan(comps, state, _csv(args.components), _csv(args.remove))
    _show_plan(actions)
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    comps, state = _load(args)
    actions = make_plan(comps, state, _csv(args.components), _csv(args.remove))
    _show_plan(actions)
    ctx = _ctx(args, dry_run=args.dry_run)
    with state:
        try:
            results = apply(comps, state, actions, ctx, allow_high=args.allow_high)
        except Held as exc:
            print(f"HELD: {exc}")
            return 3
    for line in ctx.log:
        print(("[dry-run] " if args.dry_run else "") + line)
    failed = [r for r in results if not r["ok"]]
    for r in failed:
        print(f"FAILED {r['component']}: {r['error']}")
    return 1 if failed else 0


def cmd_status(args: argparse.Namespace) -> int:
    _, state = _load(args)
    print(json.dumps({"components": {k: {"version": v["version"], "digest": v["digest"]} for k, v in state.components.items()}, "last_revision": state.data["last_revision"]}, indent=2))
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    prof = doctor.profile()
    vram = max((g["vram_total_mb"] for g in prof["gpus"]), default=0)
    wanted = models.select(models.load_models(ROOT / "models" / "models.json"), vram)
    steps = models.plan_models(wanted, models.installed_tags())
    print(json.dumps(steps, indent=2))
    if not args.apply:
        return 0
    import subprocess
    for s in steps:
        if s["action"] == "pull":
            rc = subprocess.run(s["argv"], check=False).returncode
            audit(Path(args.state_dir), "model_pull", tag=s["tag"], rc=rc)
            if rc != 0:
                return 1
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    """Pull the portal's signed desired state, verify it, then plan (and with --apply, apply) it. Report the outcome back."""
    env_path = Path(args.state_dir) / "node.env"
    if not env_path.is_file():
        print(f"no node identity at {env_path}: run `nebula-install enroll` (or `nebula-install init`) first", file=sys.stderr)
        return 2
    env = _read_env(env_path)
    missing = [k for k in IDENTITY_KEYS if not env.get(k, "").strip()]
    if missing:
        print(f"{env_path} has no value for {', '.join(missing)}: cannot sync", file=sys.stderr)
        return 2
    args.portal = args.portal or _load_config(Path(args.state_dir)).get("portal")
    if not args.portal:
        print("no portal configured: pass --portal or run `nebula-install enroll --portal URL --code CODE` first", file=sys.stderr)
        return 2
    node_id = args.node_id or env.get("NEBULA_NODE_ID", platform.node())
    comps, state = _load(args)
    try:
        desired = portal.fetch_desired(args.portal, node_id, env["NEBULA_NODE_TOKEN"])
        portal.verify(desired, env["NEBULA_NODE_SIGNING_KEY"], int(state.data["last_revision"]), node_id=node_id)
    except portal.PortalError as exc:
        print(f"sync refused: {exc}", file=sys.stderr)
        return 2
    allowed, held = consent.filter_desired(comps, list(desired.get("components", [])), consent.load(Path(args.state_dir)))
    for cid in held:
        print(f"  held    {cid:<22} not allowed by this machine's owner (see {consent.path(Path(args.state_dir))})")
    actions = make_plan(comps, state, allowed, list(desired.get("remove", [])), system=platformx.system())
    _show_plan(actions)
    if not args.apply:
        _show_model_plan(desired)
        print("plan only; add --apply to apply revision", desired["revision"])
        return 0
    ctx = _ctx(args, dry_run=False)
    with state:
        try:
            results = apply(comps, state, actions, ctx, allow_high=args.allow_high)
        except Held as exc:
            print(f"HELD: {exc}")
            portal.report(args.portal, node_id, env["NEBULA_NODE_TOKEN"], {"revision": desired["revision"], "status": "held", "detail": str(exc)})
            return 3
        if all(r["ok"] for r in results):
            state.data["last_revision"] = int(desired["revision"])
            state.save()
    model_results = _sync_models(args, desired, results)
    ok = all(r["ok"] for r in results) and all(m["ok"] for m in model_results)
    report = {"revision": desired["revision"], "status": "ok" if ok else "failed", "results": results, "installer": __version__}
    if model_results:
        report["models"] = model_results
    report.update(_pool_facts(state_dir_for_report(args)))
    if held:
        report["not_allowed"] = held
        report["detail"] = "not allowed by this machine's owner: " + ", ".join(held)
    portal.report(args.portal, node_id, env["NEBULA_NODE_TOKEN"], report)
    return 0 if ok else 1


def _show_model_plan(desired: dict) -> None:
    """Plan-only sync: show the dashboard's desired models and what --apply would do with each, so the plan isn't silent about them."""
    from . import hub
    tags = [t for t in desired.get("models") or [] if isinstance(t, str)]
    if not tags:
        return
    for tag in tags:
        if hub.is_protected_model(tag):
            print(f"  skip    model {tag:<16} protected gateway alias, never pulled")
    for step in hub.desired_models_plan(tags, models.installed_tags()):
        if step["action"] == "pull":
            print(f"  pull    model {step['tag']}")
        elif step["action"] == "noop":
            print(f"  ok      model {step['tag']:<16} already here")
        else:
            print(f"  ?       model {step['tag']:<16} {step.get('reason', 'unknown')}")


def _sync_models(args: argparse.Namespace, desired: dict, results: list[dict]) -> list[dict]:
    """Pull the desired state's models that Ollama lacks (add-only; protected gateway aliases are never pulled). Skipped when a
    component failed, and on a machine whose owner didn't choose model downloads in setup."""
    from . import hub
    tags = [t for t in desired.get("models") or [] if isinstance(t, str)]
    if not tags or not all(r["ok"] for r in results):
        return []
    owner = consent.load(Path(args.state_dir))
    if owner is not None and "models" not in (owner.get("features") or []):
        print("  held    models                 not allowed by this machine's owner (model downloads weren't chosen in setup)")
        return [{"tag": t, "ok": True, "action": "held"} for t in tags]
    out = []
    for step in hub.desired_models_plan(tags, models.installed_tags()):
        if step["action"] == "pull":
            print(f"  pull    {step['tag']}")
            rc = subprocess.run(step["argv"], check=False).returncode
            audit(Path(args.state_dir), "model_pull", tag=step["tag"], rc=rc, source="desired_state")
            out.append({"tag": step["tag"], "ok": rc == 0, "action": "pull"})
        else:
            if step["action"] == "noop":
                print(f"  ok      {step['tag']} already here")
            else:
                print(f"  failed  {step['tag']}: {step.get('reason', step['action'])}")
            out.append({"tag": step["tag"], "ok": step["action"] == "noop", "action": step["action"]})
    return out


def _hub_context(args: argparse.Namespace):
    from . import hub
    comps, state = _load(args)
    items = hub.load_catalog(ROOT / "hub" / "catalog.json", comps)
    facts = hub.facts_from_report({**doctor.profile(), "os": {"system": platformx.system()}})
    return hub, comps, state, items, facts


def cmd_hub(args: argparse.Namespace) -> int:
    """One-click installs from the shared catalog: list, install, update, remove, gui."""
    try:
        hub, comps, state, items, facts = _hub_context(args)
    except (ManifestError, ValueError) as exc:
        print(f"hub: {exc}", file=sys.stderr)
        return 2
    if args.action == "gui":
        from .hubgui import run_hub_window
        return run_hub_window(args, hub, comps, state, items, facts, lambda dry: _ctx(args, dry_run=dry))
    if args.action in ("list", "status"):
        rows = hub.listing(items, facts, state, comps, models.installed_tags())
        if args.ids:
            unknown = sorted(set(args.ids) - {r["id"] for r in rows})
            if unknown:
                print(f"hub: not in the hub catalog: {', '.join(unknown)}", file=sys.stderr)
                return 2
            rows = [r for r in rows if r["id"] in args.ids]
        if args.kind:
            rows = [r for r in rows if r["kind"] == args.kind]
        if args.json:
            print(json.dumps({"facts": facts, "items": rows}, indent=2))
            return 0
        for r in rows:
            fitness = "fits" if r["fit"]["fits"] else r["fit"]["reason"]
            if r["status"] == "not_here":
                r["status"], fitness = "dashboard only", "installs from The Hub, Models & tools"
            print(f"  {r['id']:<26} {r['kind']:<8} {r['status']:<17} {fitness}")
        return 0
    if not args.ids:
        print(f"hub {args.action}: name at least one item (see `nebula-install hub list`)", file=sys.stderr)
        return 2
    try:
        res = hub.run_hub(args.action, args.ids, items, comps, state, _ctx(args, dry_run=args.dry_run), facts, platformx.system(), force=args.force)
    except (hub.CatalogError, ManifestError) as exc:
        print(f"hub: {exc}", file=sys.stderr)
        return 2
    for line in res.lines:
        print(("[dry-run] " if args.dry_run else "") + line)
    return 0 if res.ok else 1


def state_dir_for_report(args: argparse.Namespace) -> Path:
    return Path(args.state_dir)


def _pool_facts(state_dir: Path) -> dict[str, str]:
    """What the pool router needs to reach this node: its tailnet address and the share-gate token. Both optional."""
    out: dict[str, str] = {}
    try:
        ip = hwscan.parse_tailscale_ip(hwscan._call(subprocess.run, ["tailscale", "ip", "-4"]))
    except Exception:  # noqa: BLE001 - never let a missing Tailscale break a report
        ip = ""
    if ip:
        out["tailnet_ip"] = ip
    try:
        from .shareproxy import read_token
        shared = read_token(state_dir)
        if len(shared) >= 24:
            out["share_token"] = shared
    except Exception:  # noqa: BLE001
        pass
    return out


def cmd_link(args: argparse.Namespace) -> int:
    """Serve this PC's Ollama to the pool over an outbound connection (no VPN, no open port). Runs until stopped."""
    from . import linkworker
    env = _read_env(Path(args.state_dir) / "node.env")
    if any(not env.get(k, "").strip() for k in IDENTITY_KEYS):
        print("this PC has no node identity yet: run setup (or `nebula-install enroll`) first", file=sys.stderr)
        return 2
    relay = args.relay or os.environ.get("NEBULA_LINK_RELAY") or _load_config(Path(args.state_dir)).get("relay") or linkworker.DEFAULT_RELAY
    if not relay:
        print("no relay address: pass --relay URL (ask the network's owner)", file=sys.stderr)
        return 2
    portal.check_portal_url(relay)
    ollama, local_token = args.ollama, ""
    from .shareproxy import read_token, load_limits
    share_token = read_token(Path(args.state_dir))
    if len(share_token) >= 24 and not args.direct:
        # Go through the local share gate (bound to this PC only) so the owner's limits, pause rules and model allowlist apply.
        ollama, local_token = f"http://127.0.0.1:{load_limits(Path(args.state_dir)).port}", share_token
    print(f"link: serving the pool as '{env['NEBULA_NODE_ID']}' through {relay} (outbound only; {'owner limits on' if local_token else 'direct to Ollama'})")
    linkworker.run(relay, env["NEBULA_NODE_ID"], env["NEBULA_NODE_TOKEN"], ollama, local_token=local_token)
    return 0


def _setup_hooks(args: argparse.Namespace):
    """(ctx_factory, enroll) shared by `setup` and `wizard`."""
    def ctx_factory(node_id: str) -> Context:
        args.node_id = args.node_id or node_id or None
        return _ctx(args, dry_run=False)

    def enroll(answers) -> int:
        report = hwscan.scan()
        gpus = report.get("gpus") or []
        facts = {"ram_mb": int(report.get("ram_mb", 0)), "disk_free_mb": int(report.get("disk_free_mb", 0)),
                 "vram_mb": max((int(g.get("vram_total_mb", 0)) for g in gpus), default=0)}
        if gpus:
            facts["gpu"] = ", ".join(str(g["name"]) for g in gpus)[:128]
        ns = argparse.Namespace(state_dir=args.state_dir, portal=answers.portal, code=answers.enroll_code,
                                node_id=answers.node_id or args.node_id, facts=facts)
        return cmd_enroll(ns)

    return ctx_factory, enroll


def cmd_setup(args: argparse.Namespace) -> int:
    from . import setup as setupmod
    if platformx.is_windows() and not (args.dry_run or args.list_features) and not platformx.is_admin():
        print("setup installs a background task and a firewall rule, so it needs an administrator window "
              "(right-click > Run as administrator), or use the Nebula node setup shortcut", file=sys.stderr)
        return setupmod.EXIT_USAGE
    return setupmod.run_cli(args, ROOT, *_setup_hooks(args))


def cmd_wizard(args: argparse.Namespace) -> int:
    try:
        from . import gui
    except ImportError:
        print("the setup window needs tkinter; use `setup` (it asks the same questions in the terminal)", file=sys.stderr)
        return 2
    return gui.run_wizard(ROOT, Path(args.state_dir), Path(args.components_dir), *_setup_hooks(args), node_id=args.node_id or "")


def cmd_scan(args: argparse.Namespace) -> int:
    report = hwscan.scan()
    print(json.dumps(report, indent=2) if args.json else "\n".join(hwscan.summary_lines(report)))
    return 0


def cmd_share_proxy(args: argparse.Namespace) -> int:
    from . import shareproxy
    sdir = shareproxy.share_dir(Path(args.state_dir))
    if args.action == "run":
        if args.bind and not shareproxy.valid_bind(args.bind):
            print("--bind takes an IPv4 address", file=sys.stderr)
            return 2
        return shareproxy.serve(Path(args.state_dir), bind=args.bind, token_file=Path(args.token_file) if args.token_file else None,
                                limits_file=Path(args.limits_file) if args.limits_file else None,
                                log_dir=Path(args.log_dir) if args.log_dir else None)
    if args.action == "pause":
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "paused").write_text("paused by the machine's owner\n", encoding="utf-8")
        print("sharing paused until `share-proxy resume`")
        return 0
    if args.action == "resume":
        (sdir / "paused").unlink(missing_ok=True)
        print("sharing resumed (within your limits and hours)")
        return 0
    limits = shareproxy.load_limits(Path(args.state_dir))
    print(json.dumps({"paused": (sdir / "paused").exists(), "token_present": len(shareproxy.read_token(Path(args.state_dir))) >= 24,
                      "limits": limits.__dict__}, indent=2))
    return 0


def cmd_step(args: argparse.Namespace) -> int:
    from . import nodesteps, shareproxy
    node_id = args.node_id or _read_env(Path(args.state_dir) / "node.env").get("NEBULA_NODE_ID") or platform.node()
    try:
        port = shareproxy.load_limits(Path(args.state_dir)).port
        print(nodesteps.run_step(args.name, Path(args.state_dir), node_id, platformx.self_command(), port=port,
                                  relay=_load_config(Path(args.state_dir)).get("relay", "")))
    except nodesteps.StepFailed as exc:
        print(str(exc), file=sys.stderr)
        audit(Path(args.state_dir), "step_failed", step=args.name, error=str(exc))
        return 1
    audit(Path(args.state_dir), "step", step=args.name)
    return 0


def _node_identity(args: argparse.Namespace) -> tuple[str, str, str, str] | None:
    """(portal, node_id, token, signing_key) from node.env and node.json, or None after printing what is missing."""
    env_path = Path(args.state_dir) / "node.env"
    env = _read_env(env_path)
    missing = [k for k in IDENTITY_KEYS if not env.get(k, "").strip()]
    if missing:
        print(f"no node identity in {env_path}: run `nebula-install enroll --portal URL --code CODE` first", file=sys.stderr)
        return None
    url = getattr(args, "portal", None) or _load_config(Path(args.state_dir)).get("portal")
    if not url:
        print("no portal configured: pass --portal or run `nebula-install enroll` first", file=sys.stderr)
        return None
    return url, args.node_id or env.get("NEBULA_NODE_ID", platform.node()), env["NEBULA_NODE_TOKEN"], env["NEBULA_NODE_SIGNING_KEY"]


def cmd_jobs(args: argparse.Namespace) -> int:
    """Jobs the dashboard queues for this node. Nothing runs unless this machine's owner allowed that kind here."""
    state_dir = Path(args.state_dir)
    if args.action == "list":
        policy = jobs.load_policy(state_dir)
        allowed = set(policy.get("allowed_kinds") or [])
        for kind in sorted(jobs.KINDS):
            print(f"  {'allowed' if kind in allowed else 'off':<8} {kind}")
        spaces = (policy.get("codex") or {}).get("workspaces") or {}
        for name in sorted(spaces):
            print(f"  codex workspace {name}")
        if policy.get("damaged"):
            print(f"  {jobs.policy_path(state_dir)} is damaged: nothing is allowed until it is fixed or removed")
        return 0
    if args.action in ("allow", "deny"):
        if not args.name:
            print(f"usage: nebula-install jobs {args.action} KIND", file=sys.stderr)
            return 2
        try:
            (jobs.allow_kind if args.action == "allow" else jobs.deny_kind)(state_dir, args.name)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"{args.name}: {'allowed' if args.action == 'allow' else 'off'} on this machine")
        return 0
    if args.action == "workspace":
        if not args.name or (args.path is None and not args.remove):
            print("usage: nebula-install jobs workspace NAME PATH   (or NAME --remove)", file=sys.stderr)
            return 2
        try:
            jobs.set_workspace(state_dir, args.name, None if args.remove else args.path)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"codex workspace {args.name}: {'removed' if args.remove else 'set'}")
        return 0
    ident = _node_identity(args)
    if ident is None:
        return 2
    url, node_id, token, key = ident
    if args.action == "run-once":
        try:
            done = jobs.run_once(state_dir, url, node_id, token, key)
        except portal.PortalError as exc:
            print(f"jobs: {exc}", file=sys.stderr)
            return 2
        if done is None:
            print("no job waiting")
            return 0
        print(json.dumps(done, sort_keys=True))
        return 0 if done["status"] in ("succeeded", "held") else 1
    print(f"polling {url} for jobs every {int(args.interval)} s as {node_id}; Ctrl+C stops")
    return jobs.poll(state_dir, url, node_id, token, key, interval=args.interval)


def cmd_update(args: argparse.Namespace) -> int:
    """Updates for this program: check, apply, settings (prompt / silent / off), auto (the daily task), prompt (the notifier window),
    rollback (Linux/macOS folder installs; Windows puts the old version back by itself when an update fails)."""
    from . import updater
    state_dir = Path(args.state_dir)
    try:
        if args.action == "settings":
            if args.mode or args.source or args.channel:
                s = updater.save_settings(state_dir, mode=args.mode, source=args.source, channel=args.channel)
                audit(state_dir, "update_settings", mode=s.mode, channel=s.channel)
            else:
                s = updater.load_settings(state_dir)
            print(json.dumps({"mode": s.mode, "source": s.source, "channel": s.channel, "version": __version__}, indent=2))
            return 0
        if args.action == "auto":
            return updater.auto(state_dir)
        if args.action == "prompt":
            from . import updatenotify
            return updatenotify.prompt(state_dir)
        if args.action == "rollback":
            inst = updater.install_dir()
            if inst is None or platformx.is_windows():
                print("rollback by hand is for the Linux and macOS folder installs; on Windows a failed update puts the old version back itself",
                      file=sys.stderr)
                return 2
            print(updater.rollback_folder(inst))
            audit(state_dir, "update_rollback")
            return 0
        settings = updater.load_settings(state_dir)
        rel = updater.check(settings, state_dir)
        if args.action == "check":
            info = {"current": __version__, "available": rel.version_text if rel else None, "page": rel.page if rel else "", "mode": settings.mode}
            print(json.dumps(info, indent=2) if args.json else (f"{rel.version_text} is available (this is {__version__})" if rel else f"up to date ({__version__})"))
            return 0
        # apply
        if rel is None:
            print(f"up to date ({__version__})")
            updater.write_pending(None)
            return 0
        if platformx.is_windows() and not platformx.is_admin():
            print("installing an update needs an administrator window", file=sys.stderr)
            return 2
        if not args.yes:
            if not sys.stdin.isatty():
                print(f"{rel.version_text} is available; run with --yes to install it", file=sys.stderr)
                return 3
            if input(f"Install Nebula Command node {rel.version_text} (this is {__version__})? [y/N] ").strip().lower() not in ("y", "yes"):
                print("not installed")
                return 4
        if args.mode:
            updater.save_settings(state_dir, mode=args.mode)
        print(updater.apply(rel, state_dir))
        updater.write_pending(None)
        audit(state_dir, "update_apply", version=rel.version_text)
        return 0
    except (updater.UpdateError, ValueError, OSError) as exc:
        print(f"update: {exc}", file=sys.stderr)
        audit(state_dir, "update_failed", action=args.action, error=str(exc)[:300])
        return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nebula-install", description=__doc__)
    p.add_argument("--version", action="version", version=f"nebula-install {__version__}")
    p.add_argument("--state-dir", default=str(DEFAULT_STATE))
    p.add_argument("--components-dir", default=str(ROOT / "components"))
    p.add_argument("--node-id")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the node identity").set_defaults(fn=cmd_init)
    e = sub.add_parser("enroll", help="register this node with the portal using a one-time code from the dashboard")
    e.add_argument("--portal", default=portal.DEFAULT_PORTAL, help="dashboard URL (https, or http on loopback / the tailnet); default: the address built into this installer, if any")
    e.add_argument("--code", default="", help="optional one-time code from Add node; without one this sends a join request for the owner to approve")
    e.set_defaults(fn=cmd_enroll)
    lk = sub.add_parser("link", help="serve this PC's Ollama to the pool over an outbound connection (no VPN or open port)")
    lk.add_argument("--relay", default="")
    lk.add_argument("--ollama", default="http://127.0.0.1:11434")
    lk.add_argument("--direct", action="store_true", help="skip the local share gate and talk to Ollama directly (no owner limits)")
    lk.set_defaults(fn=cmd_link)
    d = sub.add_parser("doctor", help="hardware profile and model recommendation")
    d.add_argument("--bench", action="store_true")
    d.set_defaults(fn=cmd_doctor)
    pf = sub.add_parser("preflight", help="ports, programs and disk")
    pf.add_argument("--components")
    pf.set_defaults(fn=cmd_preflight)
    for name, fn in (("plan", cmd_plan), ("apply", cmd_apply)):
        s = sub.add_parser(name)
        s.add_argument("--components", help="comma-separated ids to have installed")
        s.add_argument("--remove", help="comma-separated ids to remove (needs --allow-high on apply)")
        if name == "apply":
            s.add_argument("--dry-run", action="store_true")
            s.add_argument("--allow-high", action="store_true")
        s.set_defaults(fn=fn)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    m = sub.add_parser("models", help="plan (or with --apply, pull) the models this node's GPU can run")
    m.add_argument("--apply", action="store_true")
    m.set_defaults(fn=cmd_models)
    s = sub.add_parser("sync", help="pull, verify and plan the portal's desired state")
    s.add_argument("--portal", help="defaults to the portal saved by `enroll`")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--allow-high", action="store_true")
    s.set_defaults(fn=cmd_sync)
    from . import setup as setupmod
    st = sub.add_parser("setup", help="contributor machine: scan, choose what to install, join, configure and install (see windows-node.md)")
    setupmod.add_arguments(st)
    st.set_defaults(fn=cmd_setup)
    sub.add_parser("wizard", help="the setup window (same steps as `setup`)").set_defaults(fn=cmd_wizard)
    sc = sub.add_parser("scan", help="hardware and software scan (read-only)")
    sc.add_argument("--json", action="store_true")
    sc.set_defaults(fn=cmd_scan)
    sp = sub.add_parser("share-proxy", help="the share gate in front of this machine's Ollama: run, pause, resume, status")
    sp.add_argument("action", choices=["run", "pause", "resume", "status"])
    sp.add_argument("--bind", help="IPv4 address to listen on (default: this machine's tailnet address)")
    sp.add_argument("--token-file")
    sp.add_argument("--limits-file")
    sp.add_argument("--log-dir")
    sp.set_defaults(fn=cmd_share_proxy)
    jb = sub.add_parser("jobs", help="run jobs the dashboard queued for this node (only kinds this machine's owner allowed)")
    jb.add_argument("action", choices=["list", "allow", "deny", "workspace", "run-once", "poll"])
    jb.add_argument("name", nargs="?", help="job kind (allow/deny) or workspace name")
    jb.add_argument("path", nargs="?", help="folder for `workspace NAME PATH`")
    jb.add_argument("--remove", action="store_true", help="with `workspace NAME`: forget that workspace")
    jb.add_argument("--portal", help="defaults to the portal saved by `enroll`")
    jb.add_argument("--interval", type=float, default=15.0, help="seconds between polls (default 15)")
    jb.set_defaults(fn=cmd_jobs)
    up = sub.add_parser("update", help="check for and install updates of this program (asks first unless set to silent)")
    up.add_argument("action", choices=["check", "apply", "settings", "auto", "prompt", "rollback"])
    up.add_argument("--yes", "-y", action="store_true", help="apply: install without asking")
    up.add_argument("--json", action="store_true", help="check: machine-readable output")
    up.add_argument("--mode", choices=["prompt", "silent", "off"], help="settings/apply: prompt (ask first), silent, or off")
    up.add_argument("--source", help="settings: github:OWNER/REPO or an https release feed URL")
    up.add_argument("--channel", choices=["stable", "beta"], help="settings: beta also takes pre-releases")
    up.set_defaults(fn=cmd_update)
    hb = sub.add_parser("hub", help="install hub: one-click models, voices, tools and services from the shared catalog")
    hb.add_argument("action", choices=["list", "status", "install", "update", "remove", "gui"])
    hb.add_argument("ids", nargs="*", help="catalog item ids (see `hub list`)")
    hb.add_argument("--kind", choices=["model", "voice", "tool", "service"])
    hb.add_argument("--json", action="store_true")
    hb.add_argument("--dry-run", action="store_true")
    hb.add_argument("--force", action="store_true", help="install even if the hardware check says it won't fit")
    hb.set_defaults(fn=cmd_hub)
    stp = sub.add_parser("step", help="internal: one install step for a contributor component")
    stp.add_argument("name")
    stp.set_defaults(fn=cmd_step)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (ManifestError, portal.PortalError, StateLocked) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
