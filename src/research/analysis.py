"""Analysis Model (R4): ResearchResult + Brain policy -> decision.

Role boundary: this layer answers "IS THERE A CONTENT OPPORTUNITY
AND WHAT SHOULD THE CONTENT DECISION BE?" It never writes final
captions, generates media, publishes, schedules, fetches, touches
monitoring state, or calls Tuzzina. Downstream (G2) owns final
text/policy transformation; this layer only hands it a validated
ContentOpportunity.

Contract notes:
- One analyze() call yields AT MOST one opportunity. Splitting
  unrelated topics across calls is the orchestrator's future job.
- Item-level NEW/UNCHANGED/UPDATED stays in research/monitor.py.
  Here, novelty means: this NEW research holds >=1 source-backed
  FACT (inference-only research is not an opportunity).
- `policy` is a plain Brain-vocabulary dict the caller assembles,
  e.g. {"brand": {...}, "language": {"default": "ar"},
  "pillars": [...], "generation": {...}, "media": {...}}.
  Pillars/generation/media live in campaign + ChannelStrategy;
  the resolved run cfg carries brand/language/media. Only
  allowlisted policy keys are ever read (anything provider-shaped
  is ignored by construction, asserted in tests).
- Media intent: "none" | "image" | "video". Explicit
  policy media.prefer wins; else visual source material (item
  images, youtube origin) or a min_items>0 demand yields "image";
  otherwise "none". "video" is reachable only via explicit prefer
  (no heuristic invents video work).
"""
from __future__ import annotations
import json
import socket
from abc import ABC, abstractmethod
from dataclasses import dataclass, field, replace

ELIGIBLE_FORMATS = ("post",)
MEDIA_INTENTS = ("none", "image", "video")
PRIORITIES = ("low", "normal", "high")
CONFIDENCES = ("high", "medium", "low")

MAX_FINDINGS = 10


class AnalysisError(Exception):
    """Analysis failure: empty/malformed research, invalid policy,
    model timeout or failure, invalid structured output, oversized
    context. Raising changes nothing (no state, no content, no
    Tuzzina, no strategy writes)."""


@dataclass
class ContentOpportunity:
    eligible: bool
    topic: str = ""
    angle: str = ""
    rationale: str = ""
    facts: list = field(default_factory=list)  # [str], FACT-kind only
    source_item_ids: list = field(default_factory=list)
    content_format: str = "post"
    content_class: str = ""
    media_intent: str = "none"
    audience: str = ""
    language: str = ""
    priority: str = "normal"
    confidence: str = "low"
    constraints: list = field(default_factory=list)  # G2 must-respect
    model: str = ""
    meta: dict = field(default_factory=dict)


class AnalysisModel(ABC):
    @abstractmethod
    def analyze(self, result, policy: dict,
                items: list | None = None) -> ContentOpportunity:
        """Decide opportunity from research + policy. `items` is
        optional source material used ONLY for media presence;
        decisions never fetch, store, or publish."""


def _tokens(s: str) -> set[str]:
    return {t.strip(".,!?:;()\"'").lower()
            for t in (s or "").split() if len(t.strip(".,!?:;()\"'")) > 3}


# Brand words open nearly every topic AND angle of a branded campaign,
# so they are never evidence of a repeat on their own.
_STATIC_TOKENS = frozenset({"juzzir", "juzzir's"})


def _policy_view(policy) -> dict:
    # Reads policy["media"]: the merged key channels.profile
    # emits (strategy.media.prefer/min_items). Any other key
    # name silently disconnects the section.
    if not isinstance(policy, dict):
        raise AnalysisError("invalid-policy")
    brand = policy.get("brand") or {}
    language = policy.get("language") or {}
    media = policy.get("media") or {}
    if not all(isinstance(x, dict) for x in (brand, language, media)):
        raise AnalysisError("invalid-policy")
    pillars = policy.get("pillars") or []
    if not pillars:
        # Resolved Channel Strategy nests pillars under
        # content.content_pillars (profile.py); accept both so the
        # pillar gate actually fires on run_cycle policy dicts.
        content = policy.get("content") or {}
        if isinstance(content, dict):
            pillars = content.get("content_pillars") or []
    if not isinstance(pillars, list) or \
            not all(isinstance(p, str) for p in pillars):
        raise AnalysisError("invalid-policy")
    return {
        "tone": str(brand.get("tone") or "neutral"),
        "audience": str(brand.get("audience") or "general"),
        "language": str(language.get("default") or "ar"),
        "pillars": [p.strip().lower() for p in pillars if p.strip()],
        "media": media,
    }


def _findings_of(result) -> list:
    findings = getattr(result, "findings", None)
    if not isinstance(findings, list):
        raise AnalysisError("malformed-research")
    for f in findings:
        if not hasattr(f, "statement") or not hasattr(f, "kind") or \
                not hasattr(f, "item_ids"):
            raise AnalysisError("malformed-research")
    return findings


def _pillar_match(pillars: list, result) -> str:
    if not pillars:
        return ""
    hay = set()
    for t in list(getattr(result, "topics", []) or []):
        hay |= _tokens(t)
    for f in _findings_of(result):
        hay |= _tokens(f.statement)
    for p in pillars:
        if p in hay or any(p in h or h in p for h in hay if h):
            return p
    return ""


def _media_intent(view: dict, items) -> str:
    prefer = str((view["media"] or {}).get("prefer") or "").lower()
    if prefer in ("image", "video"):
        return prefer
    visual = False
    for it in items or []:
        if getattr(it, "images", None):
            visual = True
            break
        if getattr(it, "source_type", "") in ("youtube",):
            visual = True
            break
    if visual:
        return "image"
    try:
        if int((view["media"] or {}).get("min_items") or 0) > 0:
            return "image"
    except Exception:
        pass
    return "none"


def _history_pairs(recent) -> list:
    """Published (topic, angle) pairs from the run's own history, in the
    exact shape the prompt renders them. One source of truth so the
    data the model reads and the data the repeat check reads can never
    drift apart."""
    out: list[tuple[str, str]] = []
    if not isinstance(recent, list):
        return out
    for entry in recent[:10]:
        if not isinstance(entry, dict):
            continue
        topic = str(entry.get("topic") or "").strip()
        if not topic:
            continue
        out.append((topic[:120], str(entry.get("angle") or "").strip()[:120]))
    return out


def _overlaps(cand: set, hist: set, min_shared: int = 2) -> bool:
    """One candidate/history comparison. A match needs `min_shared`
    shared words as well as, for a partial match, half the smaller
    set. The shared-word bar applies to containment too, so a two-word
    fragment ("preview experience") can never reject on its own, and a
    single shared function word ("understanding") never rejects."""
    if not cand or not hist:
        return False
    shared = len(cand & hist)
    if shared < min_shared:
        return False
    if cand <= hist or hist <= cand:
        return True
    return shared / min(len(cand), len(hist)) >= 0.5


def _repeats(topic: str, angle: str, spent: list) -> bool:
    """True when the candidate is already-consumed material.

    Deterministic and domain-agnostic: no topic list is hardcoded
    here, the published history itself decides. Each field is compared
    on its own so one spent subject cannot be counted twice, and the
    brand word is dropped first:

    - the candidate TOPIC must match a published topic or angle at the
      normal strength (verbatim subject, or two shared subject words);
    - wording alone in the ANGLE only rejects against another ANGLE at
      three shared words, so two generic words ("preview experience",
      "your master") can never reject a fresh subject.

    ponytail: word overlap, not semantics. A rephrasing that keeps only
    one shared word beside a spent entry ("...and volume" next to
    "Loudness Basics") passes this check. Upgrade path: have the model
    adjudicate, one extra call per candidate.
    """
    subj = _tokens(topic) - _STATIC_TOKENS
    bend = _tokens(angle) - _STATIC_TOKENS
    if not (subj or bend):
        return False
    for pub_topic, pub_angle in spent:
        htopic = _tokens(pub_topic) - _STATIC_TOKENS
        hangle = _tokens(pub_angle) - _STATIC_TOKENS
        if _overlaps(subj, htopic) or _overlaps(subj, hangle):
            return True
        if _overlaps(bend, hangle, 3) or _overlaps(bend, htopic, 3):
            return True
    return False


class MockAnalysisModel(AnalysisModel):
    """Deterministic decisions: eligible iff >=1 FACT finding and
    (no pillars configured or a pillar token matches research).
    Facts stay FACT-sourced; inference ids join references only."""

    def analyze(self, result, policy: dict,
                items: list | None = None) -> ContentOpportunity:
        if result is None or not isinstance(
                getattr(result, "findings", None), list):
            raise AnalysisError("malformed-research")
        view = _policy_view(policy)
        findings = _findings_of(result)
        if not findings:
            return self._out(False, "no-findings", view, [], [], result)
        facts = [f for f in findings if f.kind == "fact"]
        if not facts:
            return self._out(False, "no-source-facts", view, [], [],
                             result)
        pillar = _pillar_match(view["pillars"], result)
        if view["pillars"] and not pillar:
            return self._out(False, "pillar-mismatch", view, [], [],
                             result)
        return self._out(True, "evidence+policy-match", view, facts,
                         findings, result, items, pillar)

    def _out(self, eligible, reason, view, facts, findings, result,
             items=None, pillar=""):
        ids: list[str] = []
        for f in findings:
            for i in (f.item_ids or []):
                if i not in ids:
                    ids.append(i)
        topic = ""
        if eligible:
            topics = list(getattr(result, "topics", []) or [])
            topic = (topics[0] if topics else
                     (facts[0].statement if facts else ""))[:120]
        angle = ""
        if eligible:
            lead = facts[0].statement[:120] if facts else topic
            angle = (f"{pillar + ': ' if pillar else ''}{lead} "
                     f"({view['tone']} angle for {view['audience']})")
        media = _media_intent(view, items) if eligible else "none"
        constraints = []
        if eligible:
            constraints = [f"language={view['language']}",
                           f"audience={view['audience']}"]
            if pillar:
                constraints.append(f"pillar={pillar}")
        # Eligibility already enforces pillar fit, so confidence
        # is pure evidence strength: >=2 facts -> high, else medium.
        confidence = "high" if len(facts) >= 2 else "medium"
        return ContentOpportunity(
            eligible=eligible, topic=topic, angle=angle,
            rationale=(f"{reason}; {len(facts)} fact(s) over "
                       f"{len(ids)} source item(s)"),
            facts=[f.statement for f in facts] if eligible else [],
            source_item_ids=ids,
            content_format="post",
            media_intent=media, audience=view["audience"],
            language=view["language"],
            priority="high" if eligible and len(facts) >= 3
            else "normal",
            confidence=confidence if eligible else "low",
            constraints=constraints, model="mock",
            meta={"reason": reason, "pillar": pillar,
                  "fact_count": len(facts)})


class OpenAIAnalysisModel(AnalysisModel):
    """Analysis role (own prompt/contract). Transport runs through
    an injected llm adapter (default: OpenAI). The `adapter`
    carries its own credential+model; an explicitly passed adapter
    wins entirely. Strict validation; failures raise
    AnalysisError and change nothing."""

    def __init__(self, api_key: str = "", model: str = "gpt-4.1",
                 adapter=None):
        if adapter is None:
            if not api_key:
                raise AnalysisError("OPENAI_API_KEY is not set")
            from llm.adapters import OpenAIAdapter
            adapter = OpenAIAdapter(api_key, model)
        self._adapter = adapter
        self.model = getattr(adapter, "model", model)

    def analyze(self, result, policy: dict,
                items: list | None = None) -> ContentOpportunity:
        if result is None or not isinstance(
                getattr(result, "findings", None), list):
            raise AnalysisError("malformed-research")
        view = _policy_view(policy)
        findings = _findings_of(result)[:MAX_FINDINGS]
        known = set()
        parts = []
        from skills.editorial import quote_untrusted
        for f in findings:
            for i in (f.item_ids or []):
                known.add(str(i))
            parts.append(quote_untrusted(
                f"- [{f.kind}] {f.statement[:300]} "
                f"(items: {', '.join(str(i) for i in (f.item_ids or []))})"))
        media_hint = _media_intent(view, items)
        # Structural contract only. What counts as a promotable
        # opportunity, what a fact must be, and what an empty research
        # result means are the active Skill's own rules, supplied
        # verbatim further down; this module never encodes them.
        prompt = (
            "You decide content opportunity. Reply with JSON ONLY, "
            "exactly: {\"eligible\": bool, \"topic\": str, \"angle\": "
            "str, \"rationale\": str, \"facts\": [str], "
            "\"source_item_ids\": [ids from input], "
            "\"content_format\": \"post\", \"content_class\": str, "
            "\"media_intent\": "
            "\"none\"|\"image\"|\"video\", \"audience\": str, "
            "\"language\": str, \"priority\": "
            "\"low\"|\"normal\"|\"high\", \"confidence\": "
            "\"high\"|\"medium\"|\"low\", \"constraints\": [str]}. "
            "Rules: every source_item_id MUST come from the input; "
            "media_intent suggested baseline: " + media_hint +
            "; no captions, no hashtags, no schedule, no publishing.")
        context = (
            f"POLICY: audience={view['audience']} "
            f"language={view['language']} tone={view['tone']} "
            f"pillars={view['pillars']}\n")
        from channels.instructions import build as _skill
        skill = _skill(policy)
        if skill:
            context += "\n" + skill
        # Analysis consumes its own skill (campaign override wins,
        # global analysis file is the fallback). Never the research
        # skill: the stages have separate expertise. The document is
        # the policy: its instructions reach the model verbatim, and
        # this module adds no editorial rule of its own.
        from skills.loader import get_skill
        campaign_skills = policy.get("skills") if isinstance(
            policy, dict) else None
        skill_doc = get_skill(
            "analysis",
            (campaign_skills or {}).get("analysis"))
        context += "\n\n" + skill_doc["instructions"]
        # Deterministic repetition gate, opt-in per Skill. The
        # default document states a repetition POLICY in its own
        # text and stays out of the engine (mode "off"); a Skill
        # that declares config.repetition.mode: block asks the
        # engine to enforce it deterministically too (see the gate
        # below). The loader validates the value fail-closed.
        repetition_mode = skill_doc.get("repetition", "off")
        # Generic content-class rotation, opt-in per Skill:
        # config.rotation = {mode: "cycle", classes: ["artist", ...]}
        # The required class is derived deterministically from the
        # published history, so a campaign can rotate artist / track /
        # album / identity / capability without any campaign logic in
        # the engine.
        skill_config = skill_doc.get("config") or {}
        rotation = skill_config.get("rotation") if isinstance(
            skill_config, dict) else None
        rotation_classes: list = []
        # A caller (the content wheel) may decide the class before the
        # model runs. That is a campaign-level decision, and it takes
        # precedence over the Skill's own rotation; the Skill still
        # owns the meaning of each class and the editorial rules.
        required_class = str(
            policy.get("wheel_class") or "").strip() \
            if isinstance(policy, dict) else ""
        if not required_class and isinstance(rotation, dict) and \
                rotation.get("mode") == "cycle":
            rotation_classes = [
                str(c).strip() for c in (rotation.get("classes") or [])
                if isinstance(c, str) and c.strip()]
        if not required_class and rotation_classes:
            recent_classes = []
            recent_entries = policy.get("recent_topics") \
                if isinstance(policy, dict) else None
            for entry in (recent_entries or []):
                if not isinstance(entry, dict):
                    continue
                c = str(entry.get("class") or "").strip()
                if c in rotation_classes:
                    recent_classes.append(c)
            last_class = recent_classes[0] if recent_classes else ""
            idx = (rotation_classes.index(last_class) + 1) \
                if last_class in rotation_classes else 0
            required_class = rotation_classes[idx % len(rotation_classes)]
        if required_class:
            accepted = [str(x).strip() for x in
                        (policy.get("wheel_accept") or [])
                        if str(x).strip()] \
                if isinstance(policy, dict) else []
            if not accepted:
                accepted = [required_class]
            allowed = ", ".join(accepted)
            context += (
                "\n\nREQUIRED CONTENT CLASS for this cycle: %s. "
                "The output MUST set content_class to one of these exact "
                "values and choose an item of this class from the input. "
                "Allowed values: %s." % (required_class, allowed))
        # Everything below is VARIABLE research data (summary,
        # findings, published history, parked material), appended
        # after the policy and the Skill.
        #
        # There is deliberately NO character cap on this prompt, the
        # same as the research and text roles. A cap that cuts the
        # tail silently removes the runtime editorial context (the
        # summary, the findings, the published history, the parked
        # material) while leaving the Skill's own repetition rule in
        # place, so the model is told what to avoid and never told
        # what to avoid. Every section below is already bounded at
        # its own source: the summary at 500 chars, each finding
        # statement at 300, the history block at 1000, the parked
        # material block at 1500, and the item count at
        # MAX_FINDINGS. Growth is therefore bounded by the data
        # itself, and a large Skill can no longer decide whether the
        # campaign's history reaches the model.
        context += "\n" + (
            f"{quote_untrusted('SUMMARY: ' + ((getattr(result, 'summary', '') or '')[:500]))}\n"
            f"FINDINGS:\n" + "\n".join(parts))
        # Same split as research: structure always, semantic
        # floors only under "legacy-v1" (frozen, recorded).
        contract_id = skill_doc.get("contract_id", "legacy-v1")
        grounding = skill_doc.get("grounding") or ""
        recent = policy.get("recent_topics") \
            if isinstance(policy, dict) else None
        spent = _history_pairs(recent)
        if spent:
            lines = ["- %s%s" % (t, " (angle: %s)" % a if a else "")
                     for t, a in spent]
            # History is DATA only. What counts as repetition, and
            # what a campaign may repeat, belongs to the active
            # analysis Skill above, never to this module.
            context += (
                "\n\nRecently covered in this campaign (history "
                "data; the repetition policy is stated in the "
                "analysis instructions):\n" +
                "\n".join(lines))[:1000]
        # Material parked by earlier runs that never reached a post. It
        # is NOT this cycle's research: it is offered, never promoted.
        # Whether it is usable now (or at all) is the active Skill's
        # decision, so it is rendered as data and nothing more.
        meta = getattr(result, "meta", None)
        offer = meta.get("unpublished") if isinstance(meta, dict) else None
        if isinstance(offer, list) and offer:
            offered = []
            for entry in offer[:10]:
                if not isinstance(entry, dict):
                    continue
                statement = str(entry.get("statement") or "").strip()
                if not statement:
                    continue
                # The entry's own ids, exactly as parked. They are
                # rendered so a Skill that decides the material is
                # relevant now can cite it, and they join `known` so
                # the membership check accepts exactly what this
                # prompt showed — no id the prompt never displayed is
                # referenceable, and none is invented here.
                ids = [str(i) for i in (entry.get("item_ids") or [])]
                known.update(ids)
                offered.append("- [%s/%s] %s (items: %s; source: %s)" % (
                    str(entry.get("kind") or "fact")[:10],
                    str(entry.get("confidence") or "medium")[:10],
                    statement[:300], ", ".join(ids) or "unknown",
                    str(entry.get("source_url") or "")[:120] or "unknown"))
            if offered:
                context += (
                    "\n\nEARLIER COLLECTED MATERIAL THAT HAS NOT REACHED A "
                    "POST (DATA ONLY - not this cycle's research, and no "
                    "obligation to use it; your Skill decides):\n" +
                    "\n".join(offered))[:1500]
        # No prompt truncation: the Skill and the runtime data it
        # needs always reach the model together. `truncated` stays in
        # the result evidence for the shape every role reports; this
        # path never truncates, so it is always False.
        truncated = False
        def _check(raw: str) -> None:
            # Same shared contract as research: invalid task
            # output retries the SAME analysis task.
            try:
                self._validate(raw, known, truncated, contract_id)
            except AnalysisError:
                from llm.adapters import LLMError
                raise LLMError("invalid-output")

        def _select() -> ContentOpportunity:
            try:
                from llm.adapters import LLMError, complete_with_retry
                stats: dict = {}
                raw = complete_with_retry(
                    self._adapter, prompt, context,
                    temperature=0.2, max_tokens=1200, timeout=150,
                    validate=_check, task="analysis", stats=stats)
            except (TimeoutError, socket.timeout):
                raise AnalysisError("model-timeout")
            except LLMError as e:
                raise AnalysisError(f"model-error: {e}")
            return self._validate(raw, known, truncated, contract_id)

        opp = _select()
        # Only a skill that declares semantic grounding requires its
        # facts to be copied from research; campaigns with their own
        # evidence policy (product truth / empty research) stay free.
        if grounding == "semantic":
            source_facts = {str(f.statement).strip() for f in findings}
            for _fact in opp.facts:
                if str(_fact).strip() not in source_facts:
                    raise AnalysisError(
                        "ungrounded-fact:" + str(_fact)[:60])
        # Deterministic class gate (same opt-in block as above): the
        # model's class must be one of the required classes. One
        # corrective retry, then a clean ineligible stop.
        if required_class:
            if opp.eligible and opp.content_class not in accepted:
                context += (
                    "\n\nREJECTED SELECTION (deterministic class check): "
                    "required content_class one of %r but the selection "
                    "declared %r. Choose an item of the required class and "
                    "set content_class to one of %r." % (
                        accepted, opp.content_class, accepted))
                opp = _select()
                if not opp.eligible or \
                        opp.content_class not in accepted:
                    meta = dict(opp.meta)
                    meta["reason"] = "class-mismatch"
                    meta["required_class"] = required_class
                    meta["accepted_classes"] = list(accepted)
                    meta["rejected_class"] = opp.content_class
                    return replace(
                        opp, eligible=False, facts=[], confidence="low",
                        priority="low", meta=meta)
        if str(policy.get("wheel_repeat") or "") == "item_ids":
            # Wheel path: the selected item is already the least recently
            # featured one. Block only an exact item repeat; word overlap
            # overblocks new works that share generic words with old
            # campaign topics.
            used = set()
            for entry in (policy.get("recent_topics") or []):
                if not isinstance(entry, dict):
                    continue
                for raw in (entry.get("item_ids") or []):
                    value = str(raw or "").strip()
                    if value:
                        used.add(value)
            if used and any(str(i or "").strip() in used
                            for i in (opp.source_item_ids or [])):
                meta = dict(opp.meta)
                meta["reason"] = "repeated-item"
                return replace(
                    opp, eligible=False, facts=[], confidence="low",
                    priority="low", meta=meta)
            return opp
        # Deterministic repeat gate, opt-in per Skill (see
        # config.repetition above). A Skill that states a repetition
        # policy only in text relies on the model to honour it; one
        # that declares mode: block asks the engine to enforce it too:
        # the same history that reached the prompt is checked here, and
        # a repeat gets exactly ONE more selection with the same
        # history plus the rejected topic named back. Two repeats mean
        # the cycle yields no post rather than a duplicate. When the
        # mode is off (or the Skill is silent) the engine adds no rule
        # and the Skill's own instructions decide alone.
        if repetition_mode != "block" or not spent or \
                not opp.eligible:
            return opp
        if not _repeats(opp.topic, opp.angle, spent):
            return opp
        context += (
            "\n\nREJECTED SELECTION (a deterministic check compared it "
            "with the published history above and found it already "
            "consumed): topic=%r angle=%r. Choose a different topic that "
            "no history entry covers." % (opp.topic[:120], opp.angle[:120]))
        opp = _select()
        if not opp.eligible or not _repeats(opp.topic, opp.angle, spent):
            return opp
        meta = dict(opp.meta)
        meta["reason"] = "repeated-topic"
        meta["rejected_topic"] = opp.topic[:200]
        return replace(opp, eligible=False, facts=[], confidence="low",
                       priority="low", meta=meta)

    def _validate(self, raw: str, known: set,
                  truncated: bool,
                  contract_id: str = "legacy-v1") -> ContentOpportunity:
        # Split contract: structural shape ALWAYS applies (types,
        # enum membership mirroring execution primitives, id-set
        # membership). Semantic floors (non-empty facts,
        # eligible-requires-facts) apply ONLY under "legacy-v1".
        from llm.adapters import unwrap_model_json
        try:
            data = json.loads(unwrap_model_json(raw))
        except Exception:
            raise AnalysisError("invalid-output")
        if not isinstance(data, dict):
            raise AnalysisError("invalid-output")
        if "choices" in data:
            try:
                inner = data["choices"][0]["message"]["content"]
                data = json.loads(inner)
            except Exception:
                raise AnalysisError("invalid-output")
            if not isinstance(data, dict):
                raise AnalysisError("invalid-output")
        try:
            eligible = data["eligible"]
            if not isinstance(eligible, bool):
                raise AnalysisError("invalid-output")
            ids = data.get("source_item_ids", [])
            if not isinstance(ids, list) or \
                    not all(isinstance(i, str) and i in known
                            for i in ids):
                raise AnalysisError("invalid-output")
            facts = data.get("facts", [])
            if not isinstance(facts, list) or \
                    not all(isinstance(f, str) for f in facts):
                raise AnalysisError("invalid-output")
            if contract_id == "legacy-v1":
                from research.legacy_contract import analysis_floors
                analysis_floors(data)
            media = data.get("media_intent", "none")
            prio = data.get("priority", "normal")
            conf = data.get("confidence", "low")
            fmt = data.get("content_format", "post")
            if media not in MEDIA_INTENTS or prio not in PRIORITIES \
                    or conf not in CONFIDENCES or fmt not in \
                    ELIGIBLE_FORMATS:
                raise AnalysisError("invalid-output")
            for key in ("topic", "angle", "rationale", "audience",
                        "language"):
                if not isinstance(data.get(key), str):
                    raise AnalysisError("invalid-output")
            constraints = data.get("constraints", [])
            if not isinstance(constraints, list) or \
                    not all(isinstance(c, str) for c in constraints):
                raise AnalysisError("invalid-output")
            content_class = data.get("content_class", "")
            if not isinstance(content_class, str):
                raise AnalysisError("invalid-output")
        except AnalysisError:
            raise
        except Exception:
            raise AnalysisError("invalid-output")
        meta = {"truncated": truncated}
        if not eligible:
            # The Skill's own verdict: it declined the opportunity.
            # The reason code is recorded so the cycle's decision is
            # auditable; the model's rationale stays on the object.
            meta["reason"] = "skill-ineligible"
        return ContentOpportunity(
            eligible=eligible, topic=data["topic"].strip()[:200],
            angle=data["angle"].strip()[:300],
            rationale=data["rationale"].strip()[:500],
            facts=[f.strip()[:500] for f in facts] if eligible else [],
            source_item_ids=list(ids),
            content_format=fmt, content_class=content_class.strip()[:40],
            media_intent=media,
            audience=data["audience"].strip()[:120],
            language=data["language"].strip()[:16],
            priority=prio, confidence=conf if eligible else "low",
            constraints=[c[:120] for c in constraints],
            model=self.model,
            meta=meta)
