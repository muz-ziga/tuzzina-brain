"""Stage-scoped Brain entry points for durable orchestration.

One Temporal workflow execution = one campaign loop; inside it,
each agent runs as its own stage invocation (separate process)
so a retryable stage failure waits and retries THAT stage
without restarting completed ones. This module implements the
stage side of that contract; the workflow owns ordering,
waiting, and advancement.

Stages (fixed vocabulary, strict order):
  research -> analysis -> text -> prompt -> execute

Each stage reads ONE JSON input file, runs existing domain
functions only (no duplicated agent logic), and prints exactly
one `BRAIN_STAGE {...}` envelope:
  {"stage": ..., "status": "SUCCESS" | "RETRYABLE_STAGE_FAILURE"
   | "TERMINAL_FAILURE", "payload": ..., "error": "..."}
Exit 0 on any well-formed envelope (even failures: the status
carries the verdict); exit 2 only when the harness itself is
broken (bad args, unreadable input, oversize output).

Payloads are plain JSON (dataclass asdict round-trips); policy
is NEVER transported (each stage rebuilds it from
campaign+strategy+channel inputs like the legacy path, so live
objects such as generators never cross a process boundary).
Outputs over 1MB fail TERMINAL (Temporal payload safety).

Deterministic identity for execute idempotency: value ids
`brainrun:{runId}:{i}:main|:comment` (mirrors the slot
`brainpub:` convention) and media keys `ai/{runId}/{i}` (R2
overwrite on replay instead of duplicate objects). The legacy
whole-run path is untouched and keeps its random-uuid behavior.
"""
from __future__ import annotations
import argparse
import json
import os
import sys
import uuid
from dataclasses import replace
from llm.adapters import LAST_USAGE

STAGE_ORDER = ("research", "analysis", "text", "prompt", "execute")

# Prior-stage outputs carried into a stage's context. Every key
# a downstream stage reads must appear here: analysis reads
# "research" (its verdict needs the findings), so dropping it
# silently starves analysis into a permanent no-findings no-op.
# The same holds for "art_direction": execute reads it, so without
# it the concept's own visual decisions (icon, slot, palette when
# the Skill declares no rotation, text alignment) are dropped and
# the composition silently falls back to the Skill defaults.
# "icon_key" is NOT here on purpose: execute derives it from the
# [icon:key] tag inside the carried "prompt" (_parse_icon_tag),
# so a second channel would only be a second thing to keep in sync.
STAGE_BASE_KEYS = ("opportunity", "research", "items", "text",
                   "prompt", "claimed", "topic", "post",
                   "art_direction")

SUCCESS = "SUCCESS"
RETRYABLE = "RETRYABLE_STAGE_FAILURE"
TERMINAL = "TERMINAL_FAILURE"

MAX_STAGE_BYTES = 1024 * 1024


def stage_envelope(stage: str, status: str, payload=None,
                   error: str = "") -> dict:
    """Stage result envelope shape (mirrors the Tuzzina-side
    contract; both sides validate it)."""
    return {"stage": stage, "status": status,
            "payload": payload, "error": error or ""}


def _harness_error(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return 2


def _load_stage_input(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        raise ValueError(f"stage-input-unreadable: {e}")
    if not isinstance(data, dict):
        raise ValueError("stage-input-must-be-mapping")
    return data


def _emit_stage(stage: str, status: str, payload=None,
                error: str = "") -> int:
    out = json.dumps(stage_envelope(stage, status, payload, error),
                     ensure_ascii=False)
    if len(out.encode("utf-8")) > MAX_STAGE_BYTES:
        out = json.dumps(stage_envelope(
            stage, TERMINAL, None,
            "stage-output-oversize"), ensure_ascii=False)
    print("BRAIN_STAGE " + out)
    return 0


def _get(d: dict, *keys: str):
    node = d
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            raise ValueError(f"stage-input-missing:{'.'.join(keys)}")
        node = node[key]
    return node


def _as_source_item(raw: dict):
    from contracts import SourceItem
    if not isinstance(raw, dict):
        raise ValueError("stage-item-not-mapping")
    try:
        return SourceItem(**{k: raw.get(k, v) for k, v in
                             (("source_id", ""), ("source_type", ""),
                              ("source_url", ""), ("title", ""),
                              ("text", ""), ("images", []),
                              ("links", []), ("hashtags", []),
                              ("published_at", ""), ("platform", ""),
                              ("item_id", ""), ("content_hash", ""),
                              ("content_class", ""))})
    except Exception as e:
        raise ValueError(f"stage-item-invalid: {e}")


def _as_research_result(raw: dict):
    from research.models import Finding, ResearchResult
    if not isinstance(raw, dict):
        raise ValueError("stage-research-not-mapping")
    try:
        findings = [Finding(**f) for f in (raw.get("findings") or [])]
        return ResearchResult(
            summary=str(raw.get("summary") or ""),
            findings=findings,
            topics=list(raw.get("topics") or []),
            entities=list(raw.get("entities") or []),
            item_ids=list(raw.get("item_ids") or []),
            earliest_published=str(raw.get("earliest_published") or ""),
            latest_published=str(raw.get("latest_published") or ""),
            model=str(raw.get("model") or ""),
            meta=dict(raw.get("meta") or {}))
    except Exception as e:
        raise ValueError(f"stage-research-invalid: {e}")


def _as_opportunity(raw: dict):
    from research.analysis import ContentOpportunity
    if not isinstance(raw, dict):
        raise ValueError("stage-opportunity-not-mapping")
    try:
        return ContentOpportunity(
            eligible=bool(raw.get("eligible")),
            topic=str(raw.get("topic") or ""),
            angle=str(raw.get("angle") or ""),
            rationale=str(raw.get("rationale") or ""),
            facts=list(raw.get("facts") or []),
            source_item_ids=list(raw.get("source_item_ids") or []),
            content_format=str(raw.get("content_format") or "post"),
            content_class=str(raw.get("content_class") or ""),
            media_intent=str(raw.get("media_intent") or "none"),
            audience=str(raw.get("audience") or ""),
            language=str(raw.get("language") or ""),
            priority=str(raw.get("priority") or "normal"),
            confidence=str(raw.get("confidence") or "low"),
            constraints=list(raw.get("constraints") or []),
            model=str(raw.get("model") or ""),
            meta=dict(raw.get("meta") or {}))
    except Exception as e:
        raise ValueError(f"stage-opportunity-invalid: {e}")


def _to_jsonable(value):
    """Dataclass/lists/dicts -> plain JSON-safe structure."""
    from dataclasses import asdict, is_dataclass
    if is_dataclass(value):
        return _to_jsonable(asdict(value))
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    return value


def _stage_base(args, run_id: str) -> dict:
    """Shared per-stage setup. Mirrors run_cycle._main wiring
    (client, store, policy incl. distribution/usage, channel
    meta) WITHOUT running any stage: every stage invocation
    rebuilds identical context from the same files+env, so a
    retried stage resumes with fresh live reads. Raises
    ValueError on configuration problems (terminal)."""
    import run_cycle as rc
    campaign = rc.load_campaign(args.campaign)
    key = os.environ.get("TUZZINA_API_KEY", "")
    base = os.environ.get("TUZZINA_API_URL", "http://127.0.0.1:4107/api")
    if not key:
        raise ValueError("missing-api-key")
    # Every research-state row this run touches belongs to its
    # campaign; the builder keeps its 2-arg seam, so the run id
    # rides on the client instead of its signature.
    client = rc._build_client(base, key)
    client.run_id = run_id
    strategy = rc.load_strategy(args.strategy_by_integration,
                                base_dir=args.strategy_base_dir)
    integ = client.get_integration(args.strategy_by_integration)
    from channels.profile import resolve_strategy
    cfg = resolve_strategy(campaign, strategy, channel_meta={
        "integration_id": integ.get("id"),
        "name": integ.get("name"),
        "identifier": integ.get("identifier"),
        "picture": integ.get("picture"),
    })
    try:
        cfg["distribution"] = client.get_content_distribution(
            args.strategy_by_integration) or {}
    except Exception:
        cfg["distribution"] = {}
    # The distribution config is a FORMAT ALLOWLIST, not a daily
    # publishing budget: a configured number says the account uses that
    # format, and only 0 disables it. Today's usage is never subtracted
    # from it, so consuming the configured amount cannot silently make a
    # format unavailable and fail an otherwise valid execute stage. The
    # per-format usage counters stay where they belong: Tuzzina's own
    # usage endpoint and the admin usage display.
    from research.monitor import MemoryStateStore
    from tuzzina.state_store import TuzzinaStateStore
    if args.dry_run:
        store = MemoryStateStore()
    else:
        store = TuzzinaStateStore(client) \
            if args.state_store == "tuzzina" else MemoryStateStore()
    # Recent published history for the decision stages. Same ledger
    # the full-cycle path already reads; the staged path was the one
    # missing it, so the decision stage saw no history at all. Pure
    # read, best-effort (never fails a run).
    try:
        from run_cycle import _recent_topics, PUBLISHED_TOPICS_CAP
        cfg["recent_topics"] = _recent_topics(
            client, PUBLISHED_TOPICS_CAP)
    except Exception:
        cfg["recent_topics"] = []
    return {"campaign": campaign, "client": client, "store": store,
            "cfg": cfg, "run_id": run_id,
            "integration_id": args.strategy_by_integration}


def _echo_roles() -> list:
    """Observability echo (adapter+protocol+model, never
    credentials). Mirrors run_cycle._main exactly."""
    out = []
    for role in ("RESEARCH", "ANALYSIS", "TEXT"):
        prefix = f"BRAIN_{role}_"
        out.append({
            "role": role.lower(),
            "adapter": (os.environ.get(prefix + "ADAPTER") or
                        "openai").strip(),
            "protocol": (os.environ.get(prefix + "PROTOCOL") or ""
                         ).strip() or None,
            "model": os.environ.get(prefix + "MODEL") or "gpt-4.1",
        })
    return out


def _trace_skill(skill_type: str, cfg: dict):
    """Skill traceability fragment for one stage (mirrors
    run_cycle._main per-stage resolution). Records the resolved
    semantic contract and flow ids so run evidence shows exactly
    which behavior version produced each stage (never silent)."""
    from skills.loader import get_skill
    campaign_skills = cfg.get("skills") if isinstance(
        cfg, dict) else None
    skill = get_skill(skill_type,
                      (campaign_skills or {}).get(skill_type))
    flow = (cfg.get("flow") or {}) if isinstance(cfg, dict) else {}
    return {"stage": skill_type, "type": skill_type,
            "id": skill["id"], "version": skill["version"],
            "source": skill.get("source", "default"),
            "contract": skill.get("contract_id", "legacy-v1"),
            "flow": str(flow.get("version") or "default-v1")}


def _classify_terminal(err: object) -> bool:
    """True when a stage failure is terminal (never retried):
    configuration, structural, and programming errors. Everything
    else follows the shared retryable/terminal classifier."""
    from stages import classify_stage_error
    return classify_stage_error(err) == "terminal"


def stage_error_envelope(stage: str, err: object) -> tuple:
    """Map ANY stage exception to its (stage, status, payload,
    error) envelope tuple. The single place where exceptions
    become envelopes, so a NameError-class harness bug here is
    impossible to ship untested (see test below)."""
    if _classify_terminal(err):
        return (stage, TERMINAL, None, str(err))
    return (stage, RETRYABLE, None, str(err))


def _stage_ctx(args, run_id: str, base: dict | None = None) -> dict:
    """Assemble the stage context: shared base setup plus role
    models/generators and pass-through prior-stage outputs.
    Mirrors the legacy _main wiring piece by piece (same
    builders, same env); behavior for any single stage matches
    what the legacy run would do at that point. `base` carries
    ONLY prior-stage outputs (opportunity/items/text/prompt/
    claimed); everything else is rebuilt identically."""
    import run_cycle as rc
    from datetime import datetime, timezone
    ctx = _stage_base(args, run_id)
    client, cfg = ctx["client"], ctx["cfg"]
    ctx["text_gen"] = rc._build_text_gen(args.mode, session_id=run_id)
    ctx["prompt_gen"] = rc._build_image_prompt_gen(
        args.mode, session_id=run_id)
    cfg["image_prompt_gen"] = ctx["prompt_gen"]
    research_model, analysis_model = rc._build_models(
        args.mode, session_id=run_id)
    ctx["research_model"] = research_model
    ctx["analysis_model"] = analysis_model
    ctx["mode"] = getattr(args, "post_mode", "draft")
    ctx["dry_run"] = bool(args.dry_run)
    ctx["state_store"] = args.state_store
    ctx["integration_id"] = args.strategy_by_integration
    ctx["schedule"] = cfg.get("schedule") or {}
    ctx["sources"] = cfg.get("sources") or []
    ctx["now"] = datetime.now(timezone.utc).isoformat()
    ctx["roles_resolved"] = _echo_roles()

    def _claimer(key: str) -> bool:
        return bool(client.claim_candidate(key, run_id))

    ctx["claimer"] = None if args.dry_run else _claimer
    if isinstance(base, dict):
        for key in STAGE_BASE_KEYS:
            if key in base:
                ctx[key] = base[key]
    return ctx


def _skill_fragment(cfg: dict, skill_type: str):
    from skills.loader import get_skill
    campaign_skills = cfg.get("skills") if isinstance(
        cfg, dict) else None
    skill = get_skill(skill_type,
                      (campaign_skills or {}).get(skill_type))
    return {"stage": skill_type, "type": skill_type,
            "id": skill["id"], "version": skill["version"],
            "source": skill.get("source", "default")}


def _stage_parser():
    """Stage CLI surface. Mirrors run_cycle's config contract
    (same names, same meanings) so stage invocations carry the
    identical configuration whole runs do; only the entry mode
    differs."""
    import argparse
    p = argparse.ArgumentParser(description="Brain stage runner")
    p.add_argument("--stage", choices=list(STAGE_ORDER),
                   required=True)
    p.add_argument("--stage-input", default="",
                   help="Path to stage input JSON ({} when empty).")
    p.add_argument("campaign", help="Path to campaign.yaml")
    p.add_argument("--strategy-by-integration", required=True)
    p.add_argument("--strategy-base-dir", default=None)
    p.add_argument("--mock", action="store_const", dest="mode",
                   const="--mock", default="--mock")
    p.add_argument("--openai", action="store_const", dest="mode",
                   const="--openai")
    p.add_argument("--post-mode", choices=["draft", "schedule", "now"],
                   default="draft")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--run-id", default="")
    p.add_argument("--state-store", choices=["memory", "tuzzina"],
                   default="memory")
    return p


def main_stage(argv=None) -> int:
    """Stage-scoped entry: --stage NAME --stage-input FILE plus
    the standard run config. Prints one BRAIN_STAGE envelope,
    exit 0. Exit 2 only when the harness itself is broken."""
    import sys as _sys
    try:
        args = _stage_parser().parse_args(argv)
    except SystemExit:
        return _harness_error("stage-args-invalid")
    return _run_stage_mode(args.stage, args.stage_input, args)


def _run_stage_mode(stage: str, input_path: str, base) -> int:
    import sys as _sys
    try:
        stage_input = _load_stage_input(input_path) if input_path \
            else {}
    except ValueError as e:
        print(f"error: {e}", file=_sys.stderr)
        return 2
    # Harness setup (files, env, client): FileNotFoundError /
    # ValueError here mean broken configuration -> exit 2.
    try:
        run_id = (getattr(base, "run_id", "") or "").strip() or \
            uuid.uuid4().hex
        if base.mode == "--mock" and not base.dry_run:
            # Same guard as the legacy path: mock bytes must never
            # reach real storage or posts.
            print("error: --mock is dry-run/test only; live runs "
                  "require --openai", file=_sys.stderr)
            return _emit_stage(stage, TERMINAL, None,
                               "mock-live-refused")
        ctx = _stage_ctx(base, run_id, stage_input)
    except (FileNotFoundError, ValueError) as e:
        print(f"error: {e}", file=_sys.stderr)
        return 2
    # Stage execution: EVERY domain failure (including ValueError
    # from stage input validation) maps to a structured
    # envelope, never a bare exit code — the workflow needs the
    # stage identity and retry/terminal verdict, not a code.
    try:
        if stage == "research":
            payload = run_research_stage(ctx)
        elif stage == "analysis":
            payload = run_analysis_stage(ctx)
        elif stage == "text":
            payload = run_text_stage(ctx)
        elif stage == "prompt":
            payload = run_prompt_stage(ctx)
        elif stage == "execute":
            payload = run_execute_stage(ctx)
        else:
            return _harness_error(f"unknown-stage:{stage}")
    except Exception as e:
        return _emit_stage(*stage_error_envelope(stage, e))
    return _emit_stage(stage, SUCCESS, payload)


def _release_keys(client, run_id: str, keys) -> None:
    """Best-effort claim release (mirrors run_cycle._release_all):
    never fails the run; expiry covers crash paths."""
    for key in list(keys or []):
        try:
            client.release_claim(key, run_id)
        except Exception:
            pass


def run_analysis_stage(ctx: dict) -> dict:
    """Analysis LLM over a validated research result. Pure read
    (no store writes); carried claims released only on this
    stage's own terminal failure."""
    client, run_id = ctx["client"], ctx["run_id"]
    claimed = ctx.get("claimed") or []
    cfg = ctx["cfg"]
    try:
        # Rehydrate: stage inputs cross processes as plain JSON;
        # the model needs attribute access (same objects the
        # legacy path passes in-process).
        research = _as_research_result(ctx.get("research") or {})
        items = [_as_source_item(r) for r in (ctx.get("items") or [])]
        wheel = (research.meta or {}).get("wheel") \
            if isinstance(research.meta, dict) else None
        if isinstance(wheel, dict) and str(wheel.get("class") or "").strip():
            cfg = dict(cfg)
            cfg["wheel_class"] = str(wheel["class"]).strip()
            cfg["wheel_accept"] = [
                str(x).strip() for x in (wheel.get("accept") or [])
                if str(x).strip()
            ] or [cfg["wheel_class"]]
            cfg["wheel_plan"] = wheel
            # The wheel already picks the least-recently-featured item,
            # and the ledger now carries item_ids. Repetition at word
            # level overblocks new works that share generic words with
            # old topics, so use item identity instead.
            cfg["wheel_repeat"] = "item_ids"
        opportunity = ctx["analysis_model"].analyze(
            research, cfg, items)
        if isinstance(wheel, dict):
            opportunity = replace(
                opportunity, meta={**(opportunity.meta or {}),
                                   "wheel": wheel})
    except Exception:
        _release_keys(client, run_id, claimed)
        raise
    if not bool(ctx.get("dry_run")):
        # The verdict is the only adoption record: an entry whose own
        # ids the Skill cited in source_item_ids was used, and that IS
        # the attempt. An offer the Skill ignored moves no counter and
        # stays parked. Bookkeeping only — what the Skill decided is
        # untouched, and no adoption happens here.
        _queue_attempt(client, getattr(opportunity, "source_item_ids", None))
    if not opportunity.eligible and not bool(ctx.get("dry_run")):
        # Findings that did not reach a post park in the queue
        # (deduped inside), where the next cycle's Skill is offered
        # them as data.
        _queue_add(client, research.findings, items,
                   str(ctx.get("now") or ""))
    # Legacy outcome map (V2 flow lookup): the verdict IS the
    # outcome. No thresholds or branches here — the flow map
    # decides what an ineligible verdict means downstream.
    return {"usage": dict(LAST_USAGE), "opportunity": _to_jsonable(opportunity),
            "claimed": list(claimed),
            "skills_used": [_trace_skill("analysis", cfg)],
            "outcome": ("eligible" if opportunity.eligible
                        else "ineligible")}


def _text_guard(cfg: dict) -> dict | None:
    """Opt-in, domain-agnostic text guard declared by the TEXT SKILL.

    config.guard = {
      mode: "block",
      allowed_hosts: [...],
      block_unsourced_urls: bool,
      block_years: bool,
      require_sourced_terms: [terms that must appear in inputs]
    }
    Absent/off keeps the exact historical text path. No campaign
    name, domain or vocabulary is hardcoded here: every value is
    the Skill's own data.
    """
    from skills.loader import get_skill
    doc = get_skill("text", (cfg.get("skills") or {}).get("text"))
    guard = (doc.get("config") or {}).get("guard")
    if not isinstance(guard, dict) or guard.get("mode") != "block":
        return None
    out = {"allowed_hosts": [], "block_unsourced_urls": True,
           "block_years": True, "require_sourced_terms": []}
    hosts = guard.get("allowed_hosts")
    if isinstance(hosts, list):
        out["allowed_hosts"] = [str(h).strip().lower()
                                for h in hosts
                                if isinstance(h, str) and h.strip()]
    for key in ("block_unsourced_urls", "block_years"):
        if key in guard:
            out[key] = bool(guard[key])
    terms = guard.get("require_sourced_terms")
    if isinstance(terms, list):
        out["require_sourced_terms"] = [str(t).strip()
                                        for t in terms
                                        if isinstance(t, str) and t.strip()]
    return out


def _guard_violations(text: str, guard: dict, items: list,
                      opportunity) -> list:
    """Pure, generic check: every URL, year and declared term in
    the generated text must be backed by the inputs given to the
    text stage. Returns machine reasons only."""
    import re as _re
    from urllib.parse import urlparse as _urlparse
    parts = []
    for it in items or []:
        for value in (getattr(it, "title", ""), getattr(it, "text", ""),
                      getattr(it, "source_url", "")):
            if isinstance(value, str) and value:
                parts.append(value)
    if opportunity is not None:
        for value in (getattr(opportunity, "topic", ""),
                      getattr(opportunity, "angle", ""),
                      getattr(opportunity, "rationale", "")):
            if isinstance(value, str) and value:
                parts.append(value)
        facts = getattr(opportunity, "facts", None)
        if isinstance(facts, list):
            parts.extend(f for f in facts if isinstance(f, str))
    for it in items or []:
        link = getattr(it, "source_url", "")
        if isinstance(link, str) and link:
            parts.append(link)
    sourced = " ".join(parts)
    out = []
    hosts = guard.get("allowed_hosts") or []
    urls = _re.findall(r"https?://[^\s<>\"\'،؛\)]+", text)
    for url in urls:
        host = (_urlparse(url).hostname or "").lower()
        if hosts and host not in hosts and not any(
                host.endswith("." + h) for h in hosts):
            out.append("host-not-allowed:" + host)
        if guard.get("block_unsourced_urls") and url not in sourced:
            out.append("url-not-sourced")
    if guard.get("block_years"):
        for year in _re.findall(r"\b(?:19|20)\d{2}\b", text):
            if year not in sourced:
                out.append("year-not-sourced:" + year)
    for term in guard.get("require_sourced_terms") or []:
        if term in text and term not in sourced:
            out.append("term-not-sourced:" + term)

    def _norm(value):
        return _re.sub(r"[^\w\u0600-\u06FF]+", " ", str(value or "")) \
            .strip().lower()

    if guard.get("require_item_terms"):
        for it in (items or [])[:1]:
            title = str(getattr(it, "title", "") or "").strip()
            if title and _norm(title) not in _norm(text):
                out.append("item-title-missing")
            author = str(getattr(it, "author", "") or "").strip()
            if author and _norm(author) not in _norm(text):
                out.append("item-author-missing")
    for term in guard.get("forbidden_terms") or []:
        needle = _norm(term)
        if needle and needle in _norm(text):
            out.append("forbidden-term:" + str(term)[:60])
    return out


def run_text_stage(ctx: dict) -> dict:
    """Text LLM via the exact shaping the pipeline uses
    (plan_generation -> shape_item_for_g2 -> generate). Pure
    read; carried claims released only on terminal failure."""
    from research.generation import (GenerationPlan, TextRequest,
                                     editorial_item_for, plan_generation,
                                     primary_item_for, shape_item_for_g2)
    client, run_id = ctx["client"], ctx["run_id"]
    claimed = ctx.get("claimed") or []
    cfg = ctx["cfg"]
    try:
        items = [_as_source_item(r) for r in (ctx.get("items") or [])]
        if ctx.get("opportunity") is None:
            # Text-only path (analysis skipped): plan straight from
            # the item, mirroring the legacy cycle exactly.
            _one = primary_item_for(None, items)
            plan = GenerationPlan(
                text=TextRequest(
                    title=(_one.title or "")[:200],
                    summary=(_one.text or "")[:4000]),
                media_intent="none",
                meta={"reason": "text-only-no-analysis"})
            opportunity = None
        else:
            opportunity = _as_opportunity(ctx.get("opportunity"))
            plan = plan_generation(
                opportunity, items,
                video_config=(cfg.get("media") or {}),
                policy=cfg)
        one = primary_item_for(opportunity, items)
        shaped = shape_item_for_g2(one or editorial_item_for(plan), plan)
        from g2.pipeline import normalize
        brand = cfg.get("brand") or {}
        summary = normalize(shaped.text)
        text = ctx["text_gen"].generate(
            shaped.title, summary, brand, cfg)
        guard = _text_guard(cfg)
        wheel = (opportunity.meta or {}).get("wheel") \
            if opportunity is not None and \
            isinstance(opportunity.meta, dict) else None
        if isinstance(wheel, dict):
            guard = dict(guard or {})
            guard.setdefault("allowed_hosts", [])
            guard.setdefault("block_unsourced_urls", True)
            guard.setdefault("block_years", True)
            content_class = str(
                getattr(opportunity, "content_class", "") or "")
            content_classes = [
                str(c).strip() for c in
                (wheel.get("content_classes") or [])
                if str(c).strip()]
            selected = str(wheel.get("selected_title") or "")
            known = [str(t) for t in (wheel.get("known_titles") or [])
                     if str(t).strip()]
            is_content = content_class in content_classes
            if is_content:
                guard["require_item_terms"] = True
            selected_item = items[0] if items else None
            own_text = " ".join([
                str(getattr(selected_item, "title", "") or ""),
                str(getattr(selected_item, "text", "") or ""),
            ]).lower() if is_content else ""
            guard["forbidden_terms"] = [
                t for t in known
                if t.strip().lower() != selected.strip().lower()
                and t.strip().lower() not in own_text
            ]
        if guard:
            violations = _guard_violations(
                text, guard, items, opportunity)
            if violations:
                # One corrective retry with the violations named back
                # as data, mirroring the analysis repeat gate. A second
                # failure is terminal: no post can be built from text
                # that invents unsourced material.
                retry_summary = (
                    summary + "\nGUARD REJECTION: "
                    + "; ".join(violations[:12])
                    + ". Rewrite using only the supplied inputs; "
                    "never add years, links or names absent from them.")
                text = ctx["text_gen"].generate(
                    shaped.title, retry_summary, brand, cfg)
                violations = _guard_violations(
                    text, guard, items, opportunity)
                if violations:
                    raise ValueError(
                        "text-guard-blocked: " + "; ".join(violations[:12]))
    except Exception:
        _release_keys(client, run_id, claimed)
        raise
    # Legacy outcome map (V2 flow lookup): image intent means the
    # prompt stage runs next, anything else goes to execute. The
    # intent itself comes from the opportunity/policy data — this
    # line only reports it as the declared outcome, it never
    # decides what the intent should be. Role gating (image role
    # off) lives in the trigger-time effective flow, not here.
    intent = ""
    if opportunity is not None:
        intent = str(getattr(opportunity, "media_intent", "") or "")
    return {"text": text, "usage": dict(LAST_USAGE),
            "claimed": list(claimed),
            "skills_used": [_trace_skill("text", cfg)],
            "outcome": ("drafted_image" if intent == "image"
                        else "drafted")}


ICON_TAG_RE = r"\[icon:([A-Za-z0-9][A-Za-z0-9._/-]{0,120})\]\s*$"


def _assets_manifest(client):
    """Synced identity manifest ({version, tree, files, docs}),
    best-effort: missing/broken reads mean no assets (current
    behavior), never a failed run."""
    try:
        row = client.get_research_state("assets-manifest")
    except Exception:
        return {}
    if not isinstance(row, dict):
        return {}
    assets = row.get("assets")
    return assets if isinstance(assets, dict) else {}


def _parse_icon_tag(prompt: str) -> tuple[str, str | None]:
    """Split the [icon:key] tag channel (the only channel the
    immutable workflow forwards: the prompt string itself). The
    model sometimes emits its own hallucinated tag mid-prompt, so
    ALL tag occurrences are stripped from the image prompt while
    the LAST well-formed one wins as the key. Legacy prompts
    (no tags) stay untouched."""
    import re as _re
    text = str(prompt or "")
    matches = list(_re.finditer(
        r"\[icon:([A-Za-z0-9][A-Za-z0-9._/-]{0,120})\]", text))
    if not matches:
        return text, None
    stripped = _re.sub(
        r"\s*\[icon:[A-Za-z0-9][A-Za-z0-9._/-]{0,120}\]", "", text)
    return stripped.strip(), matches[-1].group(1)


def _merge_layout(base: dict, override: dict) -> dict:
    """Overlay section on the zone contract.

    Zones are nested dicts (text, scrim, logo...), so a shallow merge
    would drop every sibling of an overridden zone — an ad that sets only
    a scrim color would lose its text box. One level deep is the whole
    contract; nothing is nested deeper.
    """
    merged = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def image_skill_policy(cfg: dict) -> dict:
    """The active IMAGE SKILL's own visual policy, as declared in its
    own document.

    Two optional declarations, both owned by the Skill:
      icons          "none"     -> the composition has no icon layer
                    "optional" -> an icon is allowed when the concept
                                  asks for one (default when absent)
      palette_cycle  [ "#RRGGBB", ... ] -> the concept's background
                    palette is this run's entry of that list
                    (default when absent: the concept decides)
      palette_slots_per_day  how many entries a 24h cycle has

    Brain adds no color, no taste and no opinion: it loads the
    declaration, derives the slot entry, validates the SHAPE of a
    color literal, and passes everything else through untouched.
    """
    from skills.loader import get_skill
    campaign_skills = cfg.get("skills") if isinstance(cfg, dict) else None
    doc = get_skill("image", (campaign_skills or {}).get("image"))
    config = doc.get("config")
    return config if isinstance(config, dict) else {}


def _skill_art_direction(art: dict | None, policy: dict,
                         when: str | None = None) -> dict:
    """The image direction for this run, as the active Image Skill
    declared it, with the concept's own decisions preserved.

    - icons "none"          -> no icon layer (Skill policy).
    - icons absent/optional -> the concept's decision stands, and an
                               icon is resolved from the synced
                               manifest when it asked for one.
    - palette_cycle declared-> this run's entry replaces the concept's
                               palette (Skill-declared rotation).
    - no declaration        -> exactly what the concept decided.
    Only structural rules apply here: a color must be a color literal,
    and text alignment must be left|center.
    """
    from g2.generators import is_color, slot_value
    source = art if isinstance(art, dict) else {}
    icons = str(policy.get("icons") or "optional").strip().lower()
    icon = str(source.get("icon") or "none").strip().lower()
    slot = str(source.get("slot") or "").strip().lower()
    if icons == "none":
        icon, slot = "none", ""
    elif icon == "none":
        slot = ""
    palette = [str(c).strip() for c in (source.get("palette") or [])
               if is_color(c)][:6]
    cycle = policy.get("palette_cycle")
    if isinstance(cycle, list) and [c for c in cycle if str(c).strip()]:
        slots = policy.get("palette_slots_per_day", 8)
        try:
            count = int(slots)
        except (TypeError, ValueError):
            count = 8
        palette = [slot_value(cycle, when, count)]
    align = str(source.get("text_align") or "left").strip().lower()
    if align not in ("left", "center"):
        align = "left"
    return {"icon": icon, "slot": slot, "palette": palette,
            "text_align": align, "icons_allowed": icons != "none"}


def run_prompt_stage(ctx: dict) -> dict:
    """Image Agent: explicit visual-concept decision, then image-prompt
    rendering from that concept (prompt only, never bytes). Pure
    read; carried claims released only on terminal failure.

    The visual POLICY is the active Image Skill's: it decides whether
    an icon is part of the composition and which colors the background
    may use. This stage only resolves the run's entry of a declared
    rotation, picks an icon from the synced manifest when the Skill
    allows one and the concept asked for it, and renders the prompt.
    """
    client, run_id = ctx["client"], ctx["run_id"]
    claimed = ctx.get("claimed") or []
    cfg = ctx["cfg"]
    try:
        # A campaign whose image Skill declares a composition profile
        # does not need an LLM prompt: the profile is the direction and
        # Tuzzina's standalone composer executes it. Campaigns without
        # a profile keep the exact existing path below.
        from g2.composition import composition_from_policy
        if composition_from_policy(cfg) is not None:
            return {"prompt": "cover-blur-card", "claimed": list(claimed),
                    "icon_key": None, "concept": {},
                    "art_direction": {}, "outcome": "ready"}
        brand = cfg.get("brand") or {}
        topic = str(ctx.get("topic") or "")
        post = ctx.get("post")
        if not isinstance(post, dict):
            post = {}
        post.setdefault("topic", topic)
        gen = ctx.get("prompt_gen")
        icon_key = None
        prompt = None
        concept = None
        if gen is not None and hasattr(gen, "generate_concept"):
            # Explicit visual-concept decision, own step, same stage:
            # semantic post payload + the channel's Visual Brief in,
            # one small concept structure out. Prompt rendering below
            # consumes that concept instead of deciding the visual idea
            # from the topic label.
            concept = gen.generate_concept(post, cfg)
        policy = image_skill_policy(cfg)
        art = _skill_art_direction(
            (concept or {}).get("art_direction"), policy, ctx.get("now"))
        if isinstance(concept, dict) and concept:
            concept["art_direction"] = art
        if gen is not None and hasattr(gen, "generate_prompt"):
            if concept is not None:
                prompt = gen.generate_prompt(
                    topic, brand, cfg, post, concept=concept)
            else:
                prompt = gen.generate_prompt(topic, brand, cfg, post)
        else:
            prompt = ""
        if art.get("icon") == "use" and art.get("slot") and \
                gen is not None and hasattr(gen, "select_icon"):
            # The Skill allows icons and the concept asked for one:
            # resolve it from the synced identity manifest (existing
            # generic mechanism, never an engine preference).
            try:
                manifest = _assets_manifest(client)
                icon_key = gen.select_icon(
                    topic, manifest.get("assets", manifest))
            except Exception:
                icon_key = None
            if icon_key:
                prompt = (prompt or "").rstrip() + "\n[icon:%s]" % icon_key
    except Exception:
        _release_keys(client, run_id, claimed)
        raise
    return {"prompt": prompt, "claimed": list(claimed),
            "icon_key": icon_key, "concept": concept,
            "art_direction": art, "outcome": "ready"}


def _distribution_targets(cfg: dict, integration_id: str) -> list:
    """Campaign channels that receive the content this run generated,
    minus the run's own channel. Order is the campaign's; duplicates
    and the generator itself are never targets."""
    out = []
    for raw in (cfg.get("publish_targets") or []):
        target = str(raw or "").strip()
        if not target or target == integration_id or target in out:
            continue
        out.append(target)
    return out


def _mirror_intent(intent, target: str):
    """The same content addressed to another channel. Only the
    integration id and the deterministic row ids change; text, media,
    companion, tags and policy stay byte-identical, and the platform
    adapter shapes them for the target at inject time. Distinct row
    ids keep a stage replay idempotent per channel."""
    from dataclasses import replace
    ids = []
    for raw in (intent.value_ids or []):
        value = str(raw)
        head, sep, kind = value.rpartition(":")
        ids.append("%s:%s:%s" % (head, target, kind) if sep else
                   "%s:%s" % (value, target))
    return replace(intent, integration_id=target, value_ids=ids)


def run_execute_stage(ctx: dict) -> dict:
    """Assemble (deterministic replay of validated text+prompt),
    resolve media, inject. THE side-effect stage: releases held
    claims on every terminal outcome (success included),
    mirroring the legacy run. Dry-run performs zero writes
    (packages/intents computed, nothing resolved or injected).
    Every downstream helper is the existing function — only the
    text/prompt LLM calls are replaced by validated replay, and
    row/media ids are deterministic for idempotent replays."""
    from g2.generators import (FixedPromptGenerator, FixedTextGenerator,
                               TuzzinaImageGenerator)
    from g2.pipeline import build_package
    from g3.planner import plan
    from injection.intent import build_intent, split_companion
    from injection.service import InjectionService
    from injection.trace import StderrTracer
    from research.formats import (allowed_from_distribution,
                                  gate_media_for_roles,
                                  select_format)
    from research.generation import (editorial_item_for, image_gen_for,
                                     plan_generation, primary_item_for,
                                     shape_item_for_g2)
    from run_cycle import _post_ids, _record_published_topic
    client, run_id = ctx["client"], ctx["run_id"]
    cfg = dict(ctx["cfg"])
    claimed = list(ctx.get("claimed") or [])
    dry_run = bool(ctx.get("dry_run"))
    mode = ctx.get("mode") or "draft"
    integration_id = ctx.get("integration_id") or ""
    schedule = ctx.get("schedule") or {}
    brand = cfg.get("brand") or {}
    language = cfg.get("language") or {}
    hs_cfg = cfg.get("hashtags") or {"enabled": True}
    links_policy = cfg.get("links_policy", "hide")
    result = {"post_ids": [], "media": [], "intents": 0,
              "packages": 0, "committed": True, "value_ids": [],
              "media_prompts": []}
    try:
        opportunity = _as_opportunity(ctx.get("opportunity") or {})
        items = [_as_source_item(r) for r in (ctx.get("items") or [])]
        text = str(ctx.get("text") or "")
        prompt = ctx.get("prompt")
        fixed_policy = dict(cfg)
        # Replay the prompt the run validated when one was handed in.
        # Otherwise use the campaign's configured Image Agent prompt
        # generator, which _stage_ctx already installed. An image-role
        # run must never ask Tuzzina to generate from an EMPTY prompt;
        # when no Image Agent is configured either, build_package's
        # deterministic branch (topic + visual block + Image Skill)
        # produces the prompt instead.
        fixed_policy["image_prompt_gen"] = (
            FixedPromptGenerator(prompt) if (prompt or "").strip()
            else cfg.get("image_prompt_gen"))
        # Media + format gates. The media intent itself comes from the
        # analysis Skill (role gating is architectural). The format
        # allowlist is a Tuzzina account constraint, so it stays — but
        # a refusal is an OPERATIONAL failure, not a content decision:
        # the run fails loudly with the reason instead of reporting a
        # successful run that silently produced nothing. The facts are
        # parked first so the material is not lost.
        eff_media, _media_reason = gate_media_for_roles(
            opportunity.media_intent, cfg.get("roles"))
        allowed = allowed_from_distribution(cfg.get("distribution"))
        fmt, freason = select_format(
            eff_media, links_policy, allowed)
        if fmt is None:
            result["format_reason"] = freason
            if not dry_run:
                _queue_add(client,
                           _opp_pseudo_findings(opportunity, items),
                           items, str(ctx.get("now") or ""))
            raise ValueError("format-not-allowed: " + str(freason))
        gen_plan = plan_generation(
            opportunity, items,
            video_config=(cfg.get("media") or {}), policy=cfg)
        gen_plan.format = fmt
        video_resolve = None
        if not dry_run:
            def video_resolve(req, _client=client):  # noqa (closure)
                return _client.generate_video(
                    req.video_type, req.output, req.prompt, req.params)
        if gen_plan.video is not None:
            result["video_deferred"] = [gen_plan.video.prompt]
            if video_resolve is not None:
                # Executed video: failure fails the stage (no state
                # advance, no fake ref). Success records {id, path}.
                # Mirrors the legacy cycle exactly.
                try:
                    ref = video_resolve(gen_plan.video)
                except Exception as e:
                    raise ValueError(f"{type(e).__name__}: {e}")
                if not isinstance(ref, dict) or not ref.get("id") \
                        or not ref.get("path"):
                    raise ValueError("video resolve returned no "
                                     "media reference")
                result["video_media"] = [ref]
        gen_image = image_gen_for(gen_plan, TuzzinaImageGenerator())
        # A decision may carry no source item (a campaign policy may
        # route an empty research state into an editorial fallback);
        # the generic editorial unit keeps the pipeline whole without
        # ever looking like collected material.
        _one = primary_item_for(opportunity, items) \
            or editorial_item_for(gen_plan)
        packages = []
        if _one is not None:
            shaped = shape_item_for_g2(_one, gen_plan)
            # Destination comes from the run's own integration
            # context (channel_meta.identifier), never a central
            # channel default; the item's own platform is the
            # fallback when the integration exposes none.
            platform = str(
                ((fixed_policy.get("channel_meta") or {})
                 .get("identifier") or "") or _one.platform or "")
            packages.append(build_package(
                shaped, brand, language, hs_cfg, links_policy,
                FixedTextGenerator(text), gen_image,
                platform=platform, limits=None,
                policy=fixed_policy))
        result["packages"] = len(packages)
        planned = plan(packages, schedule)
        intents = []
        # Packages, planned posts, and intents align 1:1 (same
        # zip as the legacy execution half).
        for index, (pkg, p) in enumerate(zip(packages, planned)):
            intent = build_intent(
                integration_id=integration_id, content=p.content,
                media=[], publish_at=p.planned_at, mode=mode,
                hashtags=list(p.tags),
                link=p.source_ref if links_policy == "attach" else "",
                links_policy=links_policy, post_kind="post",
                settings={}, cta_style=brand.get("cta_style") or
                "Learn more")
            _, companion = split_companion(text)
            base = "brainrun:%s:%d" % (run_id, index)
            intent.value_ids = [base + ":main"] + (
                [base + ":comment"] if companion.strip() else [])
            intents.append((intent, pkg))
            result["value_ids"].extend(intent.value_ids)
            for _m in pkg.media:
                if isinstance(_m, dict) and _m.get("prompt"):
                    result["media_prompts"].append(_m["prompt"])
        result["intents"] = len(intents)
        distribution_targets = _distribution_targets(cfg, integration_id)
        result["publish_targets"] = distribution_targets
        for intent, _pkg in intents:
            for target in distribution_targets:
                result["value_ids"].extend(
                    _mirror_intent(intent, target).value_ids)
        if dry_run or not intents:
            if not dry_run:
                # Eligible but nothing to inject: park the facts
                # for the next cycle instead of dropping them.
                _queue_add(client,
                           _opp_pseudo_findings(opportunity, items),
                           items, str(ctx.get("now") or ""))
            # Legacy outcome map: no intents still ends the chain.
            result["outcome"] = "done"
            return result
        from run import _resolve_media
        from g2.generators import AD_LAYOUT as _LAYOUT
        from g2.generators import campaign_ad_overlay
        service = InjectionService(tracer=StderrTracer())
        # The image direction is whatever the active Image Skill
        # declared and the concept decided; the engine only resolves the
        # transport (an [icon:key] tag becomes the compositor's icon
        # reference) and keeps the structural fields.
        policy = image_skill_policy(cfg)
        art = _skill_art_direction(ctx.get("art_direction"), policy,
                                   ctx.get("now"))
        prompt, tag_icon = _parse_icon_tag(prompt)
        icon_key = tag_icon if art.get("icon") == "use" else None
        # The campaign owns the layer that goes ON TOP of its own
        # backgrounds (its logo, its scrim color, where its headline
        # sits). Resolved from the campaign document and merged over the
        # zone contract, so a campaign that configures nothing ships
        # exactly the default layout.
        overlay = campaign_ad_overlay((cfg or {}).get("ad"))
        campaign_layout = dict(_LAYOUT)
        if overlay.get("layout"):
            campaign_layout = _merge_layout(campaign_layout,
                                            overlay["layout"])
        # The campaign's requested generated-image size: its image.aspect
        # maps to the exact pixel pair the worker accepts, merged into
        # the layout so the compositor scales every zone to the canvas
        # the model was told about. Unknown aspect fails closed BEFORE
        # any image is attempted; absent keeps the default canvas.
        image_section = (cfg or {}).get("image") or {}
        if isinstance(image_section, dict):
            from g2.generators import AD_IMAGE_SIZES
            aspect = str(image_section.get("aspect") or "").strip()
            if aspect:
                dim = AD_IMAGE_SIZES.get(aspect)
                if dim is None:
                    raise ValueError(
                        "image.aspect: unsupported '%s' "
                        "(must be one of %s)" % (
                            aspect, ", ".join(sorted(AD_IMAGE_SIZES))))
                campaign_layout = _merge_layout(
                    campaign_layout,
                    {"width": dim[0], "height": dim[1]})
        overlay_layer_id = str(cfg.get("overlay_layer") or "").strip() or None
        art_direction = {
            "icon": "use" if icon_key else "none",
            "slot": str(art.get("slot") or "") if icon_key else "",
            "palette": list(art.get("palette") or [])[:6],
            "text_align": str(art.get("text_align") or "left"),
        }
        if overlay.get("logo"):
            art_direction["logo"] = overlay["logo"]
        # Composed ads: the headline is the main post's first line,
        # best-effort, and independent of the icon channel — a
        # failed icon pick must never drop the text layer.
        main = str(text or "").split("---COMPANION---", 1)[0]
        # The compositor renders the headline verbatim on the image,
        # so any model markdown would print literally (e.g. "**...").
        # Reuse the post-text cleaner: strip the markup, keep words.
        from skills.editorial import clean_model_text
        headline = None
        for line in main.splitlines():
            if line.strip():
                cleaned = clean_model_text(line.strip())[:160].strip()
                if cleaned:
                    headline = cleaned
                    break
        post_ids: list = []
        media_refs: list = []
        # The campaign's active roles are its stage requirement, so a
        # package that carries no image can never be injected while the
        # image role is active. This is the mechanical invariant at the
        # point the result is finalized; WHAT the image shows stays
        # with the Image Skill.
        image_required = "image" in (cfg.get("roles") or [])
        for index, (intent, pkg) in enumerate(intents):
            images = []
            for m in pkg.media:
                up = _resolve_media(
                    client, m,
                    key_hint="ai/%s/%d" % (run_id, index),
                    headline=headline, icon_key=icon_key,
                    layout=dict(campaign_layout), art_direction=art_direction,
                    overlay_layer_id=overlay_layer_id)
                if not isinstance(up, dict) or not up.get("id"):
                    raise ValueError(
                        "image-required: the image role is active but "
                        "image generation produced no image")
                images.append({"id": up["id"], "path": up["path"]})
                media_refs.append({"id": up["id"], "path": up["path"]})
            if image_required and not images:
                raise ValueError(
                    "image-required: the image role is active but the "
                    "package carries no image")
            intent.media = images
            injected = service.inject(intent, client)
            post_ids.extend(_post_ids(injected.get("response")))
            # One generation, every campaign channel: the same text
            # and media are addressed to each target and shaped by
            # that target's platform adapter at inject time. The
            # generator's own channel above is never a target.
            for target in distribution_targets:
                mirrored = service.inject(
                    _mirror_intent(intent, target), client)
                post_ids.extend(_post_ids(mirrored.get("response")))
            # Optional bonus: the same generated image as a Story on
            # every channel of this run. The flag is campaign-owned
            # and lives in the campaign doc (the resolved cfg never
            # carries unknown sections), so read it from ctx. Add-on
            # only: a per-channel failure is logged and never fails
            # the stage; only the first image is used (IG stories are
            # single-media) and story rows carry no deterministic ids
            # (stories are ephemeral, they never replay).
            _story_cfg = (ctx.get("campaign") or {}).get("story")
            # afterMinutes > 0 switches to the AFTER-POST mode (a
            # one-shot story then reads the real permalink after the
            # publish), so the same-moment story stands down and a
            # cycle never double-stories the same image.
            if (isinstance(_story_cfg, dict)
                    and _story_cfg.get("enabled")
                    and not _story_cfg.get("afterMinutes") and images):
                from dataclasses import replace as _replace
                _story_targets = [intent.integration_id] \
                    + list(distribution_targets)
                for _tgt in _story_targets:
                    # Story carries the SAME link policy as the main
                    # post (DRY: no parallel policy). The campaign link
                    # therefore appears in the story caption as text
                    # (Tuzzina's story publishing = caption + media),
                    # which works on any channel. Companion is cleared
                    # because stories reject comments.
                    _main_text = str(intent.content or "").split(
                        "---COMPANION---", 1)[0].strip()
                    story = _replace(intent, integration_id=_tgt,
                                     post_kind="story",
                                     media=images[:1],
                                     value_ids=None,
                                     content=_main_text, companion="")
                    try:
                        s_inj = service.inject(story, client)
                        _sids = _post_ids(s_inj.get("response"))
                        post_ids.extend(_sids)
                        print(f"run_id={run_id} story[{_tgt}] -> "
                              f"{len(_sids)}")
                    except Exception as e:
                        print(f"run_id={run_id} STORY-SKIP[{_tgt}] "
                              f"{type(e).__name__}: {e}",
                              file=sys.stderr)
        result["post_ids"] = post_ids
        result["media"] = media_refs
        if not dry_run and ctx.get("state_store") == "tuzzina" and \
                opportunity is not None:
            wheel = (opportunity.meta or {}).get("wheel") \
                if isinstance(opportunity.meta, dict) else None
            extra = {}
            if isinstance(wheel, dict):
                extra = {
                    "item_ids": list(
                        getattr(opportunity, "source_item_ids", []) or []),
                    "state": "" if str(mode).lower() == "now"
                    else str(mode).lower(),
                    "wheel_slot": wheel.get("slot"),
                    "wheel_bucket": wheel.get("bucket", ""),
                }
            _record_published_topic(
                client, opportunity.topic, opportunity.angle,
                getattr(opportunity, "content_class", ""), **extra)
        if post_ids:
            # Published = gone from the queue; whatever remains
            # there is still unpublished by definition.
            _queue_consume(client, opportunity.source_item_ids
                           if opportunity is not None else [])
        result["outcome"] = "done"
        return result
    finally:
        _release_keys(client, run_id, claimed)


QUEUE_SOURCE = "unpublished-queue"
QUEUE_CAP = 10  # entries kept; small enough for one stage envelope
QUEUE_MAX_ATTEMPTS = 3  # real uses before a stale entry drops


def _field(o, name: str, default=""):
    if isinstance(o, dict):
        return o.get(name, default)
    return getattr(o, name, default)


def _queue_key(item_ids, statement: str) -> str:
    ids = [str(i) for i in (item_ids or []) if str(i).strip()]
    if ids:
        return ids[0]
    return "q:" + (statement or "")[:120]


def _queue_load(client):
    """Unpublished findings, oldest first. None on transport
    failure (callers must skip saves then, never clobber the
    queue with a partial view); [] when the queue is empty."""
    try:
        row = client.get_research_state(QUEUE_SOURCE)
    except Exception:
        return None
    if not isinstance(row, dict):
        return []
    cands = row.get("candidates")
    if not isinstance(cands, dict):
        return []
    out = [e for e in cands.values() if isinstance(e, dict)]
    out.sort(key=lambda e: str(e.get("queued_at") or ""))
    return out


def _queue_save(client, entries) -> None:
    """Best-effort persist. Reuses the opaque `candidates` state
    key, so no server change is needed. Never fails the run."""
    try:
        client.save_research_state(
            QUEUE_SOURCE,
            {"candidates": {
                _queue_key(e.get("item_ids"),
                           str(e.get("statement") or "")): e
                for e in (entries or [])[:QUEUE_CAP]}})
    except Exception:
        pass


def _queue_entry(finding, items_by_id: dict, now: str) -> dict:
    ids = [str(i) for i in (_field(finding, "item_ids") or [])]
    stub = {}
    for i in ids:
        if i in items_by_id:
            stub = items_by_id[i]
            break
    conf = _field(finding, "confidence", "medium")
    kind = _field(finding, "kind", "fact")
    return {
        "statement": str(_field(finding, "statement") or "")[:500],
        "kind": kind if kind in ("fact", "inference") else "fact",
        "confidence": conf if conf in ("high", "medium", "low")
        else "medium",
        "item_ids": ids,
        "excerpt": str(_field(finding, "excerpt") or "")[:300],
        "title": str(_field(stub, "title") or "")[:200],
        "text": str(_field(stub, "text") or "")[:2000],
        "source_url": str(_field(stub, "source_url") or "")[:500],
        "attempts": 0, "queued_at": now}


def _items_by_id(items) -> dict:
    out = {}
    for it in items or []:
        for k in (str(_field(it, "item_id") or ""),
                  str(_field(it, "source_id") or "")):
            if k and k not in out:
                out[k] = it
    return out


def _queue_add(client, findings, items, now: str) -> None:
    """Park findings that did not reach a post (dedupe by key,
    attempts preserved, capped). The next cycle's Skill is offered
    them as data; using them is its decision, not this module's."""
    queued = _queue_load(client)
    if queued is None:
        return
    items_by_id = _items_by_id(items)
    have = {_queue_key(e.get("item_ids"),
                       str(e.get("statement") or ""))
            for e in queued}
    for f in findings or []:
        if not str(_field(f, "statement") or "").strip():
            continue
        e = _queue_entry(f, items_by_id, now)
        key = _queue_key(e["item_ids"], e["statement"])
        if key not in have:
            have.add(key)
            queued.append(e)
    # Entries that spent their attempts are never offered again, so
    # they leave here rather than occupying capped queue space.
    _queue_save(client, [e for e in queued
                         if int(e.get("attempts") or 0) < QUEUE_MAX_ATTEMPTS])


def _unpublished_offer(client) -> list:
    """Material parked earlier, offered to the next stage as DATA.

    Read-only: offering is an observation, not an attempt to use the
    material. The counter moves only where a Skill adopts an entry
    (`_queue_attempt`), so material a campaign keeps declining stays
    parked instead of ageing out, and the attempt cap still applies
    to the entries that were actually used. Nothing here is converted
    into this cycle's research: it is returned as an offer the next
    stage's Skill may accept or ignore. Brain does not decide that
    earlier material is what this run is about; the responsible Skill
    does.
    """
    from research.models import MAX_FINDINGS
    queued = _queue_load(client)
    if not queued:
        return []
    use = []
    for e in queued:
        if int(e.get("attempts") or 0) >= QUEUE_MAX_ATTEMPTS:
            # The entry already used its real attempts: stale.
            continue
        use.append({
            "statement": str(e.get("statement") or "")[:500],
            "kind": str(e.get("kind") or "fact"),
            "confidence": str(e.get("confidence") or "medium"),
            "item_ids": [str(i) for i in (e.get("item_ids") or [])],
            "title": str(e.get("title") or "")[:200],
            "source_url": str(e.get("source_url") or "")[:500],
            "attempts": int(e.get("attempts") or 0),
            "queued_at": str(e.get("queued_at") or ""),
        })
        if len(use) >= MAX_FINDINGS:
            break
    return use


def _queue_attempt(client, source_item_ids) -> None:
    """Record one real attempt per parked entry a Skill adopted.

    The adoption record IS the verdict: the entry keeps its own
    `item_ids`, so an id the verdict cites identifies the entry
    without any parallel identity being invented. Counters are
    preserved (never reset) and an entry that used its last attempt
    drops here, the same staleness rule the offer reads. An offer the
    Skill ignored moves nothing. Best-effort: never fails a run.
    """
    queued = _queue_load(client)
    if not queued:
        return
    used = {str(i) for i in (source_item_ids or []) if str(i).strip()}
    if not used:
        return
    out, moved = [], False
    for e in queued:
        if not ({str(i) for i in (e.get("item_ids") or [])} & used):
            out.append(e)
            continue
        moved = True
        attempts = int(e.get("attempts") or 0) + 1
        if attempts >= QUEUE_MAX_ATTEMPTS:
            # Last attempt spent: the entry is stale and never offered
            # again, so it leaves the queue instead of occupying it.
            continue
        out.append(dict(e, attempts=attempts))
    if moved:
        _queue_save(client, out)



def _queue_consume(client, source_item_ids) -> None:
    """Drop queued entries that reached a post (published =
    gone; whatever remains is still unpublished)."""
    queued = _queue_load(client)
    if not queued:
        return
    used = {str(i) for i in (source_item_ids or [])}
    rest = [e for e in queued
            if not (e.get("item_ids") and
                    {str(i) for i in e["item_ids"]} <= used)]
    if len(rest) != len(queued):
        _queue_save(client, rest)


# ponytail: queue lives in the stage path only; the legacy
# run_cycle keeps forward-only behavior until a legacy run
# proves it needs the same treatment.


def _opp_pseudo_findings(opportunity, items) -> list:
    """Finding-shaped dicts from an opportunity that produced no
    post (execute sees facts, not findings), so the material can
    park in the queue like any other unposted finding."""
    by_id = _items_by_id(items)
    conf = _field(opportunity, "confidence", "medium")
    conf = conf if conf in ("high", "medium", "low") else "medium"
    sids = [str(s) for s in
            (_field(opportunity, "source_item_ids") or [])]
    out = []
    for fact in (_field(opportunity, "facts") or []):
        if not str(fact or "").strip():
            continue
        ids = [s for s in sids if s in by_id] or list(by_id)[:1]
        out.append({"statement": str(fact)[:500], "kind": "fact",
                    "confidence": conf, "item_ids": ids,
                    "excerpt": str(fact)[:300]})
    return out


def _research_agent_skill(cfg: dict):
    """The assigned research skill doc when it declares a CUSTOM
    semantic contract. Absent contract means the frozen legacy
    path (unchanged behavior), so this returns None."""
    from skills.loader import get_skill
    campaign_skills = cfg.get("skills") if isinstance(cfg, dict) \
        else None
    doc = get_skill("research",
                    (campaign_skills or {}).get("research"))
    if doc.get("contract_id") != "custom" or not doc.get("contract"):
        return None
    return doc


def _agent_trace(loop: dict) -> list:
    """Redacted turn log for run evidence: action/tool names and
    the final outcome only — no prompts, no raw outputs, no
    source content. Proves the loop shape (invoke → tool calls →
    final) without leaking anything. A loop-level stop (budget
    exhaustion) is recorded as its own outcome here too, so the
    distinction can never collapse downstream."""
    trace = []
    for entry in (loop.get("history") or []):
        if not isinstance(entry, dict):
            continue
        result = entry.get("result")
        trace.append({
            "action": "tool_call",
            "tool": str(entry.get("tool") or ""),
            "ok": bool(isinstance(result, dict) and result.get("ok")),
            "error": str(result.get("error") or "")
            if isinstance(result, dict) else "",
        })
    trace.append({"action": "final",
                  "outcome": loop.get("outcome")
                  if loop.get("outcome") is not None
                  else (loop.get("error") or None),
                  "error": str(loop.get("error") or "")})
    return trace


def _agent_discovered_items(history) -> list:
    """SourceItem-shaped dicts for everything the agent discovered
    through capabilities (typed records already match the stage
    item shape). Used for evidence, dedupe, and downstream
    citation; never treated as instructions."""
    out = []
    for entry in history or []:
        if not isinstance(entry, dict):
            continue
        result = entry.get("result")
        if not isinstance(result, dict) or not result.get("ok"):
            continue
        for rec in result.get("items") or []:
            if isinstance(rec, dict) and rec.get("item_id"):
                out.append(rec)
    return out


def _mark_discovered_seen(store, items, now: str) -> None:
    """Dedupe bookkeeping for agent-discovered material: the same
    canonical identity a later discovery would produce, committed
    under one agent source id so a later cycle does not rediscover
    the same pages. Best-effort: bookkeeping never fails a run."""
    if not items:
        return
    try:
        from research.monitor import classify_candidates
        source_id = "discovery-agent"
        candidates = [{"carrier": it, "item_id": it.get("item_id", ""),
                       "content_hash": "",
                       "published_at": it.get("published_at", "")}
                      for it in items if it.get("item_id")]
        _classified, pending = classify_candidates(
            source_id, candidates, store.load(source_id), now)
        pending.commit(store)
    except Exception:
        pass


def _research_agent_payload(ctx, out, roles, skills, store,
                            pending, dry_run) -> dict:
    """Phase 2 research path: the agent loop owns the decision
    (capability calls, or a declared final outcome). Emptiness is
    data here — the agent is invoked with `items = []` exactly as
    with items; there is no empty-input branch on this path."""
    from research import agent_loop, tools
    from research.models import MAX_ITEMS, ResearchError
    cfg = ctx["cfg"]
    skill_doc = _research_agent_skill(cfg)
    contract = skill_doc["contract"]
    try:
        tool_limits = tools.enabled_tools(cfg.get("capabilities"))
    except tools.ToolError as e:
        raise ResearchError("capabilities-invalid:" + str(e))
    budget = agent_loop.campaign_tool_budget(cfg.get("budgets"))
    model = ctx.get("research_model")
    if not hasattr(model, "agent_turn"):
        raise ResearchError("research-model-cannot-run-agent")

    def _invoke(system: str, user: str) -> str:
        return model.agent_turn(system, user)

    loop = agent_loop.run_loop(
        invoke=_invoke, skill_doc=skill_doc, contract=contract,
        tool_names=list(tool_limits), tool_limits=tool_limits,
        tool_calls=budget, items=out.items, now=str(ctx.get("now") or ""))

    error = loop.get("error") or ""
    if error and error != "budget_exhausted":
        # Real failure (malformed turns, exhausted liveness,
        # transport): loud, and the stage retry contract applies.
        raise ResearchError("research-agent:" + error)
    if error == "budget_exhausted" and not loop.get("outcome"):
        # Policy outcome: the campaign budget is spent. A clean
        # stop, never an exception (design: stop(budget_exhausted)).
        # Recorded as its OWN outcome — never reinterpreted as
        # no_material (gate: the distinction must survive in
        # trace/history forever).
        for res in pending:
            res.commit(store)
        return {"items": [], "research": None, "claimed": [],
                "committed": True,
                "sources_checked": len(out.sources),
                "items_new": len(out.items),
                "discovery": _to_jsonable(out.sources),
                "roles": roles,
                "roles_resolved": ctx.get("roles_resolved") or [],
                "skills_used": skills, "queued": False,
                "outcome": "budget_exhausted",
                "agent_usage": loop.get("usage") or {},
                "agent_trace": _agent_trace(loop)}

    discovered = _agent_discovered_items(loop.get("history"))
    all_items = (_to_jsonable(out.items[:MAX_ITEMS]) + discovered)
    if not dry_run:
        _mark_discovered_seen(store, discovered,
                              str(ctx.get("now") or ""))
    for res in pending:
        res.commit(store)

    artifacts = loop.get("artifacts") or {}
    findings = artifacts.get("findings")
    has_findings = isinstance(findings, list) and len(findings) > 0
    # Parked material is attached whenever the queue holds any, with
    # no condition on what this cycle found: whether earlier material
    # is relevant is the next stage's Skill's call, never this
    # module's. It is offered as data and never promoted to findings.
    offer = [] if dry_run else _unpublished_offer(ctx["client"])
    if not has_findings:
        research = None
        if offer:
            research = _empty_research()
            research["meta"]["unpublished"] = offer
        return {"items": [], "research": research,
                "claimed": list(out.claimed), "committed": True,
                "sources_checked": len(out.sources),
                "items_new": len(out.items),
                "discovery": _to_jsonable(out.sources),
                "roles": roles,
                "roles_resolved": ctx.get("roles_resolved") or [],
                "skills_used": skills, "queued": bool(offer),
                "outcome": loop.get("outcome"),
                "agent_usage": loop.get("usage") or {},
                "agent_trace": _agent_trace(loop)}

    research = {
        "summary": str(artifacts.get("summary") or "")[:1000],
        "findings": [f for f in findings if isinstance(f, dict)],
        "topics": [str(t)[:60] for t in (artifacts.get("topics") or [])
                   if isinstance(t, str)][:10],
        "entities": [str(e)[:60] for e in (artifacts.get("entities") or [])
                     if isinstance(e, str)][:10],
        "item_ids": sorted({str(i.get("item_id"))
                            for i in all_items
                            if isinstance(i, dict) and i.get("item_id")}),
        "model": "agent",
        "meta": {"outcome": loop.get("outcome"),
                 "usage": loop.get("usage") or {}},
    }
    if offer:
        research["meta"]["unpublished"] = offer
    return {"items": all_items[:MAX_ITEMS * 2],
            "research": research,
            "claimed": list(out.claimed), "committed": True,
            "sources_checked": len(out.sources),
            "items_new": len(out.items),
            "discovery": _to_jsonable(out.sources),
            "roles": roles,
            "roles_resolved": ctx.get("roles_resolved") or [],
            "skills_used": skills, "queued": False,
            "outcome": loop.get("outcome"),
            "agent_usage": loop.get("usage") or {},
            "usage": dict(LAST_USAGE),
            "agent_trace": _agent_trace(loop)}


def _empty_research() -> dict:
    """A valid research result that carries no findings.

    Shape-identical to every other research result the stage emits
    (it is a ResearchResult, not a sentinel), so the next stage always
    receives the same data type whatever the collectors found. The
    stage reports success; what an empty result means for the run is
    the next stage's Skill, never this module.
    """
    from research.models import ResearchResult
    return _to_jsonable(ResearchResult(
        summary="", findings=[], topics=[], entities=[], item_ids=[],
        earliest_published="", latest_published="", model="", meta={}))


def _wheel_pool(pending) -> list:
    """Every classified carrier with a content class, deduped by
    identity, in collection order. This is the catalogue the wheel
    chooses from; it is NOT limited to NEW items, because an LRU
    re-feature intentionally reuses material already seen."""
    out = []
    seen = set()
    for result in pending or []:
        carriers = list(getattr(result, "catalogue", []) or [])
        carriers += [getattr(c, "item", None)
                     for c in (getattr(result, "items", []) or [])]
        for item in carriers:
            if item is None or not getattr(item, "content_class", ""):
                continue
            item_id = (getattr(item, "item_id", "") or
                       getattr(item, "source_id", "") or
                       getattr(item, "source_url", ""))
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            out.append(item)
    return out


def _wheel_known_titles(pool, content_classes) -> list:
    """Bounded list of catalogue titles the text guard can treat as
    known work names. It is data, never an instruction. The class
    vocabulary is the campaign's wheel declaration, not a built-in
    music taxonomy."""
    wanted = {str(c).strip() for c in (content_classes or [])
              if str(c).strip()}
    titles = []
    seen = set()
    for item in pool or []:
        if getattr(item, "content_class", "") not in wanted:
            continue
        title = str(getattr(item, "title", "") or "").strip()
        if title and title not in seen:
            seen.add(title)
            titles.append(title[:120])
        if len(titles) >= 60:
            break
    return titles


def _wheel_select(pending, recent, wheel: dict, plan=None):
    """Plan the next slot and pick its LRU item. Falls back to the
    other bucket only when the campaign explicitly opts in; a wheel
    must never silently replace identity with content (or vice
    versa)."""
    from research.wheel import plan_next, select_lru
    if plan is None:
        plan = plan_next(recent, wheel)
    if plan is None:
        return None, None
    pool = _wheel_pool(pending)
    selected = select_lru(pool, recent, plan["class"])
    if selected is None and plan.get("bucket") == "content":
        # An exhausted content class (for example, every album was
        # already featured) must not wedge the whole wheel: try the
        # next content class in the campaign's own order. The slot
        # stays a content slot, so the 70/30 mix is untouched.
        classes = [str(c) for c in (plan.get("content_classes") or [])
                   if str(c).strip()]
        if plan["class"] in classes:
            start = classes.index(plan["class"]) + 1
            for cls in classes[start:] + classes[:start]:
                selected = select_lru(pool, recent, cls)
                if selected is not None:
                    plan = dict(plan, **{"class": cls, "accept": [cls],
                                         "fallback_content": True})
                    break
    if selected is None and wheel.get("fallback") is True:
        from research.wheel import fallback_class
        alt = fallback_class(plan, wheel)
        selected = select_lru(pool, recent, alt)
        if selected is not None:
            identity_classes = [
                str(x).strip() for x in
                (plan.get("identity_classes")
                 or wheel.get("identity_classes") or ["identity"])
                if str(x).strip()]
            accepted = identity_classes if alt in identity_classes \
                else [alt]
            plan = dict(plan, **{"class": alt, "accept": accepted,
                                 "fallback": True})
    if selected is not None:
        plan = dict(plan)
        plan["item_id"] = (getattr(selected, "item_id", "") or
                           getattr(selected, "source_id", "") or
                           getattr(selected, "source_url", ""))
        plan["selected_title"] = str(
            getattr(selected, "title", "") or "")[:200]
        plan["known_titles"] = _wheel_known_titles(
            pool, plan.get("content_classes") or [])
    return plan, selected


def run_research_stage(ctx: dict) -> dict:
    """Collect + claim + research LLM. Commits collection state
    on success (mirrors the legacy cycle); on failure nothing is
    committed so a later retry redelivers the same NEW items.
    Claims are HELD on success (execute releases at the end, like
    the legacy run); released here only on this stage's own
    terminal failure."""
    from research.cycle import (ClaimFailed, CycleResult,
                                claim_collected_items,
                                collect_all_sources)
    from research.models import MAX_ITEMS
    store, cfg = ctx["store"], ctx["cfg"]
    client, run_id = ctx["client"], ctx["run_id"]
    dry_run = bool(ctx.get("dry_run"))
    out = CycleResult()
    pending: list = []
    from skills.loader import SKILL_TYPES
    raw_roles = cfg.get("roles") if isinstance(cfg, dict) else None
    if isinstance(raw_roles, list) and raw_roles:
        roles = [r for r in SKILL_TYPES if r in raw_roles]
    else:
        roles = list(SKILL_TYPES)
    skills = [_trace_skill("research", cfg)] \
        if "research" in roles else []
    wheel_cfg = cfg.get("wheel") if isinstance(cfg, dict) else None
    is_wheel = bool(isinstance(wheel_cfg, dict)
                    and wheel_cfg.get("pattern")
                    and "research" in roles)
    wheel_plan = None
    sources = ctx["sources"]
    if is_wheel:
        # Plan BEFORE collecting: the wheel knows which class it
        # needs, so the cycle fetches only that class's sources
        # instead of polling every identity page and every catalogue
        # page on every tick. The plan is pure (ledger + config).
        from research.wheel import fallback_class, plan_next
        wheel_plan = plan_next(cfg.get("recent_topics") or [], wheel_cfg)
        wanted = wheel_plan["class"]
        class_sources = [s for s in ctx["sources"]
                         if str(s.get("class") or "").strip() == wanted]
        index_sources = [s for s in ctx["sources"]
                         if s.get("index") is True
                         and s not in class_sources]
        fallback_sources = []
        if wheel_cfg.get("fallback") is True:
            alt = fallback_class(wheel_plan, wheel_cfg)
            fallback_sources = [s for s in ctx["sources"]
                                if str(s.get("class") or "").strip() == alt
                                and s not in class_sources]
        if not class_sources and not fallback_sources:
            raise ValueError("wheel-source-class-missing:" + wanted)
        sources = class_sources + index_sources + fallback_sources
    collect_all_sources(sources, store, ctx["now"], out, pending)
    if not is_wheel:
        try:
            claim_collected_items(out, ctx.get("claimer"))
        except ClaimFailed:
            _release_keys(client, run_id, out.claimed)
            raise
    # The wheel chooses ONE item before the model sees anything.
    # This is what makes the 70/30 mix and the LRU rotation
    # deterministic: the model writes about the selected item, it
    # does not choose a class or a work from a pile.
    if is_wheel:
        plan, selected = _wheel_select(
            pending, cfg.get("recent_topics") or [], wheel_cfg,
            plan=wheel_plan)
        if selected is None:
            for res in pending:
                res.commit(store)
            research = _empty_research()
            research["meta"]["wheel"] = dict(
                plan or {}, reason="no-wheel-item")
            return {"items": [], "research": research,
                    "claimed": [],
                    "committed": True,
                    "sources_checked": len(out.sources),
                    "items_new": len(out.items),
                    "discovery": _to_jsonable(out.sources),
                    "roles": roles,
                    "roles_resolved": ctx.get("roles_resolved") or [],
                    "skills_used": skills, "queued": False,
                    "outcome": "findings"}
        if not dry_run:
            try:
                claimed_out = CycleResult(items=[selected])
                claim_collected_items(
                    claimed_out, ctx.get("claimer"))
                out.claimed = list(claimed_out.claimed)
            except ClaimFailed:
                _release_keys(client, run_id, out.claimed)
                raise
        try:
            result = ctx["research_model"].research([selected], cfg)
        except Exception:
            _release_keys(client, run_id, out.claimed)
            raise
        if not isinstance(result.meta, dict):
            result.meta = {}
        result.meta["wheel"] = plan
        # The wheel is a scoped decision: parked material from other
        # cycles must not compete with the selected item.
        result.meta.pop("unpublished", None)
        for res in pending:
            res.commit(store)
        return {"items": _to_jsonable([selected]),
                "research": _to_jsonable(result),
                "claimed": list(out.claimed),
                "committed": True,
                "sources_checked": len(out.sources),
                "items_new": len(out.items),
                "discovery": _to_jsonable(out.sources),
                "roles": roles,
                "roles_resolved": ctx.get("roles_resolved") or [],
                "skills_used": skills, "queued": False,
                "outcome": "findings"}
    # Phase 2 split: a research skill declaring a CUSTOM semantic
    # contract runs the generic agent loop (capability calls, no
    # empty-input branch). Every other skill keeps the frozen
    # legacy path below, byte-identical to before.
    if "research" in roles and _research_agent_skill(cfg) is not None:
        return _research_agent_payload(
            ctx, out, roles, skills, store, pending, dry_run)
    if not out.items:
        for res in pending:
            res.commit(store)
        # Nothing was collected: this stage still SUCCEEDED with a
        # valid EMPTY result (findings: []). Material parked earlier is
        # offered to the next stage as data and nothing else; whether
        # that material is usable now is the next stage's Skill's call.
        offer = [] if dry_run else _unpublished_offer(client)
        research = _empty_research()
        if offer:
            research["meta"]["unpublished"] = offer
        return {"items": [], "research": research,
                "claimed": [],
                "committed": True,
                "sources_checked": len(out.sources),
                "items_new": 0,
                "discovery": _to_jsonable(out.sources),
                "roles": roles,
                "roles_resolved": ctx.get("roles_resolved") or [],
                "skills_used": skills, "queued": bool(offer),
                "outcome": "findings"}
    if "research" not in roles:
        # Research role off: collection still ran (items needed
        # downstream), but no LLM call — mirrors the legacy
        # research-off path exactly.
        for res in pending:
            res.commit(store)
        # Carry at most what the research LLM would read
        # (MAX_ITEMS): the full collection (up to 80 items x
        # ~4KB) bursts the 512KB stage envelope and kills the
        # run with oversize payload. Claims stay held; execute
        # releases them. items_new keeps the discovery count.
        return {"items": _to_jsonable(out.items[:MAX_ITEMS]),
                "research": None,
                "claimed": list(out.claimed),
                "committed": True,
                "sources_checked": len(out.sources),
                "items_new": len(out.items),
                "discovery": _to_jsonable(out.sources),
                "roles": roles,
                "roles_resolved": ctx.get("roles_resolved") or [],
                "skills_used": skills,
                # Legacy outcome map: research role off never runs
                # the model, so downstream treats it as "proceed
                # without research" (V1 text-only path).
                "outcome": "off"}
    try:
        result = ctx["research_model"].research(out.items, cfg)
    except Exception:
        _release_keys(client, run_id, out.claimed)
        raise
    for res in pending:
        res.commit(store)
    if not dry_run:
        # Parked material is attached whenever the queue holds any, with
        # no condition on what this cycle found: the next stage's Skill
        # decides whether earlier material is relevant. Data only, never
        # promoted to findings here.
        offer = _unpublished_offer(client)
        if offer:
            result.meta["unpublished"] = offer
    return {"items": _to_jsonable(out.items[:MAX_ITEMS]),
            "research": _to_jsonable(result),
            "claimed": list(out.claimed),
            "committed": True,
            "sources_checked": len(out.sources),
            "items_new": len(out.items),
            "discovery": _to_jsonable(out.sources),
            "roles": roles,
            "roles_resolved": ctx.get("roles_resolved") or [],
            "skills_used": skills, "queued": False,
            # Legacy outcome map: the model ran and returned a valid
            # result, so downstream proceeds (analysis decides).
            "outcome": "findings"}
