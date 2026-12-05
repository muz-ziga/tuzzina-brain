"""Research Model (R3): SourceItems -> structured findings.

Role boundary: this layer answers "WHAT DID WE FIND?" It
summarizes, extracts facts, and records model inference WITHOUT
deciding anything downstream (no publish/format/platform/schedule
choices — those belong to the future Analysis phase and G2).

Rules enforced here and in tests:
- input is already-collected material only (never fetches URLs,
  never touches monitoring state, never calls Tuzzina);
- output is strictly validated structured data (no prose trust);
- every finding traces to input item ids (fact vs inference is
  explicit, so Analysis can never mistake a guess for a source);
- confidence is a controlled vocabulary (high|medium|low), never
  invented decimals;
- failures raise ResearchError and change nothing downstream.

Transport: OpenAIResearchModel speaks OpenAI chat directly in the
same stdlib style as the (temporary) text generator, but as a
SEPARATE role with its own prompt/contract — the two roles are
never merged. MockResearchModel is deterministic for tests.
"""
from __future__ import annotations
import json
import re
import socket
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

FACT = "fact"
INFERENCE = "inference"
HIGH = "high"
MEDIUM = "medium"
LOW = "low"

MAX_ITEMS = 20
MAX_TEXT_CHARS = 2000
MAX_FINDINGS = 50

_STOP = {"the", "and", "for", "with", "this", "that", "from", "into",
        "your", "you", "are", "was", "were", "has", "have", "will",
        "about", "there", "their", "what", "when", "which", "video",
        "على", "من", "في", "إلى", "أن", "ما", "هذا", "هذه", "التي",
        "الذي", "مع", "بين", "بعد", "قبل", "عند", "كل", "غير"}


class ResearchError(Exception):
    """Research failure: empty/malformed input, model timeout or
    failure, invalid structured output, oversized context. Raising
    never marks source items as processed (this layer owns no
    monitoring state at all)."""


@dataclass
class Finding:
    statement: str
    kind: str  # FACT | INFERENCE
    confidence: str  # HIGH | MEDIUM | LOW
    item_ids: list = field(default_factory=list)
    excerpt: str = ""


@dataclass
class ResearchResult:
    summary: str
    findings: list = field(default_factory=list)  # [Finding]
    topics: list = field(default_factory=list)  # [str]
    entities: list = field(default_factory=list)  # [str]
    item_ids: list = field(default_factory=list)  # inputs covered
    earliest_published: str = ""
    latest_published: str = ""
    model: str = ""
    meta: dict = field(default_factory=dict)


class ResearchModel(ABC):
    @abstractmethod
    def research(self, items: list,
                 policy: dict | None = None) -> ResearchResult:
        """Interpret already-collected SourceItems. Pure decision
        over input data: no fetch, no state, no Tuzzina. `policy`
        is the optional merged Channel Strategy profile; live
        models render it into the prompt via the Content Skill,
        mocks accept-and-ignore it (deterministic output)."""


def _trace_id(item) -> str:
    return (getattr(item, "item_id", "") or
            getattr(item, "source_id", "") or
            getattr(item, "source_url", ""))


def _check_items(items) -> list:
    if not isinstance(items, list) or not items:
        raise ResearchError("empty-input")
    if len(items) > MAX_ITEMS * 4:
        raise ResearchError("oversized-context")
    for i, it in enumerate(items):
        if not hasattr(it, "title") or not hasattr(it, "text"):
            raise ResearchError(f"malformed-item-{i}")
    return items


def _bound_text(s: str) -> tuple[str, bool]:
    s = s or ""
    if len(s) > MAX_TEXT_CHARS:
        return s[:MAX_TEXT_CHARS], True
    return s, False


def _tokens(s: str) -> list[str]:
    return [t.strip(".,!?:;()\"'").lower() for t in (s or "").split()]


def _keywords(items, limit: int = 5) -> list[str]:
    counts: dict[str, int] = {}
    for it in items:
        for t in _tokens(f"{it.title} {it.text}"):
            if len(t) > 4 and t not in _STOP:
                counts[t] = counts.get(t, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _ in ranked[:limit]]


def _entities(items) -> list[str]:
    found: list[str] = []
    for it in items:
        for m in re.finditer(r'"([^"]{3,60})"', it.text or ""):
            if m.group(1) not in found:
                found.append(m.group(1))
        for m in re.finditer(r"(?<!\w)@([\w]{2,30})", it.text or ""):
            h = "@" + m.group(1)
            if h not in found:
                found.append(h)
    return found[:10]


def _date_range(items) -> tuple[str, str]:
    dates = sorted({it.published_at for it in items
                    if getattr(it, "published_at", "")})
    if not dates:
        return "", ""
    return dates[0], dates[-1]


class MockResearchModel(ResearchModel):
    """Deterministic findings for tests: one FACT per item (title
    as claim, lead excerpt, trace id) plus one INFERENCE naming the
    shared top topic across all inputs. No network, no randomness."""

    def research(self, items: list,
                 policy: dict | None = None) -> ResearchResult:
        items = _check_items(list(items))
        findings: list[Finding] = []
        for it in items:
            tid = _trace_id(it)
            if not tid:
                raise ResearchError("missing-trace-id")
            text, _ = _bound_text(it.text)
            findings.append(Finding(
                statement=(it.title or "").strip()[:300],
                kind=FACT,
                confidence=HIGH if it.published_at else MEDIUM,
                item_ids=[tid],
                excerpt=text[:200]))
        topics = _keywords(items)
        if topics:
            findings.append(Finding(
                statement=f"Shared topic across inputs: {topics[0]}",
                kind=INFERENCE, confidence=LOW,
                item_ids=[_trace_id(it) for it in items], excerpt=""))
        earliest, latest = _date_range(items)
        return ResearchResult(
            summary=(f"{len(items)} item(s): " +
                     "; ".join((it.title or "").strip()[:80]
                               for it in items))[:500],
            findings=findings, topics=topics,
            entities=_entities(items),
            item_ids=[_trace_id(it) for it in items],
            earliest_published=earliest, latest_published=latest,
            model="mock",
            meta={"inputs": len(items), "truncated": False})


_SAFE_CONTEXT = {
    "الألبوم", "ألبوم", "المقاطع", "مقاطع", "أغاني", "الفنان", "فنان",
    "يحتوي", "يضم", "صدر", "صدور", "عام", "سنة", "هو", "هي", "من", "في",
    "على", "الى", "إلى", "مع", "هذا", "هذه", "الذي", "التي", "و", "أو",
    "كان", "اسم", "يسمى", "لديه", "لها", "له", "بير", "بواسطة", "تاريخ", "إصدار", "المرتبط", "مرتبط",
    "المقطع", "للمقطع", "للمقاطع", "المذكور", "المذكورة", "المذكورين",
    "الصفحة", "منصة", "تحمل", "العنوان", "بعنوان", "يعنون", "الفنانين",
    "المدة", "حقل", "قيمة", "المصدر", "يوجد", "ورد", "الواردة", "الواردة",
    "موزيقا", "muzziga", "خلال", "يذكر", "ذكرت", "تذكر", "يشير", "حسب",
    "وفق", "ضمن", "داخل", "عبر", "المادة", "النص", "المعلومة", "البيانات",
}
_MONTHS = {
    "يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4, "مايو": 5, "يونيو": 6,
    "يوليو": 7, "أغسطس": 8, "سبتمبر": 9, "أكتوبر": 10, "نوفمبر": 11,
    "ديسمبر": 12,
}


def _grounded_statement(statement, source_text: str) -> bool:
    """True when every content word of a fact exists in the source.

    Glue words and date words derived from an ISO date in the source
    are allowed; any other word is a new claim and fails closed.
    """
    src = str(source_text or "").lower()
    for token in str(statement or "").replace("،", " ").replace(",", " ").split():
        t = token.strip('.:;!؟()[]{}"\'«»‹›').lower()
        if len(t) < 3 or t.isdigit():
            continue
        if t in src or t in _SAFE_CONTEXT:
            continue
        month = _MONTHS.get(t)
        if month and ("-%02d-" % month) in src:
            continue
        return False
    return True


def verify_fact_grounding(adapter, items: list, findings: list) -> None:
    """Ask a strict verifier whether each FACT is entailed by the source.

    A word-level allowlist cannot distinguish a neutral Arabic synonym
    from an invented entity type, so it rejected valid research and
    burned paid retries. The verifier sees ONLY the raw source text and
    the claim: any new entity, entity type, gender, number, date or
    detail makes the claim unsupported and the stage fails closed.
    """
    facts = [f for f in findings if getattr(f, "kind", "") == FACT]
    if not facts:
        return
    from llm.adapters import LLMError, unwrap_model_json
    blocks = []
    for it in items[:MAX_ITEMS]:
        text, _ = _bound_text(getattr(it, "text", ""))
        blocks.append("ID: " + _trace_id(it) + "\nTEXT: " + text)
    claims = "\n".join(
        str(i) + ". " + str(f.statement) for i, f in enumerate(facts))
    system = (
        "You are a strict fact checker. SOURCE ITEMS are the only "
        "evidence. For each CLAIM, decide if it is fully supported. "
        "A claim is supported ONLY if every entity, entity type, "
        "gender, number, date, and detail in it appears explicitly in "
        "the source. A faithful paraphrase of the same fact IS "
        "supported. Any added or renamed detail is NOT. "
        "Reply JSON ONLY, exactly: {\"supported\":[true,false,...]} "
        "with one boolean per claim in the same order. No other keys, "
        "no prose."
    )
    try:
        raw = adapter.complete(
            system,
            "SOURCE ITEMS:\n" + "\n---\n".join(blocks) +
            "\n\nCLAIMS:\n" + claims,
            temperature=0, max_tokens=200, timeout=90)
        data = json.loads(unwrap_model_json(raw))
    except Exception:
        raise LLMError("invalid-output")
    supported = data.get("supported") if isinstance(data, dict) else None
    if not isinstance(supported, list) or len(supported) != len(facts):
        raise LLMError("invalid-output")
    for ok, f in zip(supported, facts):
        if ok is not True:
            raise LLMError("ungrounded-fact:" + str(f.statement)[:80])


class OpenAIResearchModel(ResearchModel):
    """Research role (separate prompt/contract from text generation).
    Transport runs through an injected llm adapter (default:
    OpenAI). The `adapter` carries its own credential+model; an
    explicitly passed adapter wins entirely. Returns strictly
    validated ResearchResult or raises ResearchError. Never fetches,
    never stores, never publishes."""

    def __init__(self, api_key: str = "", model: str = "gpt-4.1",
                 adapter=None):
        if adapter is None:
            if not api_key:
                raise ResearchError("OPENAI_API_KEY is not set")
            from llm.adapters import OpenAIAdapter
            adapter = OpenAIAdapter(api_key, model)
        self._adapter = adapter
        self.model = getattr(adapter, "model", model)

    def research(self, items: list,
                 policy: dict | None = None) -> ResearchResult:
        items = _check_items(list(items))[:MAX_ITEMS]
        blocks, truncated = [], False
        for it in items:
            text, cut = _bound_text(it.text)
            truncated = truncated or cut
            from skills.editorial import quote_untrusted
            blocks.append(quote_untrusted(
                f"ID: {_trace_id(it)}\nTitle: {(it.title or '').strip()}\n"
                f"Published: {it.published_at or 'unknown'}\n"
                f"Text: {text}"))
        # STRUCTURE ONLY. What counts as a finding, what makes one a
        # fact or an inference, how confident it must be, and when an
        # empty result is the right answer are the Research Skill's
        # own rules (src/skills/research.yaml states them for the
        # default skill). The engine states the result shape and the
        # identity rule that validation enforces, and nothing else.
        prompt = (
            "You research collected source items. Reply with JSON ONLY, "
            "exactly: {\"summary\": str, \"findings\": [{\"statement\": "
            "str, \"kind\": \"fact\"|\"inference\", \"confidence\": "
            "\"high\"|\"medium\"|\"low\", \"item_ids\": [ids from the "
            "input], \"excerpt\": str}], \"topics\": [str], \"entities\": "
            "[str]}. Every finding MUST list only input IDs. No other "
            "keys, no prose outside the JSON.")
        from channels.instructions import build as _skill
        skill = _skill(policy)
        if skill:
            prompt += "\n\n" + skill
        from skills.loader import get_skill
        campaign_skills = policy.get("skills") if isinstance(
            policy, dict) else None
        skill_doc = get_skill(
            "research",
            (campaign_skills or {}).get("research"))
        prompt += "\n\n" + skill_doc["instructions"]
        # Semantic floors follow the skill's declared contract
        # ("legacy-v1" when absent: frozen current behavior,
        # recorded in evidence). Structural shape always applies.
        contract_id = skill_doc.get("contract_id", "legacy-v1")
        grounding = skill_doc.get("grounding") or ""
        body_text = "\n\n---\n\n".join(blocks)

        def _check(raw: str) -> None:
            # Contract failures retry at the shared execution
            # layer: translate to its invalid-output code so a
            # reasoning-only / malformed / schema-invalid reply
            # repeats the SAME task instead of failing the run.
            try:
                self._validate(raw, items, truncated, contract_id)
            except ResearchError:
                from llm.adapters import LLMError
                raise LLMError("invalid-output")

        try:
            from llm.adapters import LLMError, complete_with_retry
            stats: dict = {}
            raw = complete_with_retry(
                self._adapter, prompt, body_text,
                temperature=0.2, max_tokens=4000, timeout=90,
                validate=_check, task="research", stats=stats)
        except (TimeoutError, socket.timeout):
            raise ResearchError("model-timeout")
        except LLMError as e:
            raise ResearchError(f"model-error: {e}")
        return self._validate(raw, items, truncated, contract_id)

    def agent_turn(self, system: str, user: str,
                   *, timeout: int = 90,
                   max_tokens: int = 1500) -> str:
        """ONE agent-loop turn: transport only, NO contract
        validation here. The loop owns turn validation (it counts
        malformed turns and can adapt), so this call retries only
        transport/classified failures — never a contract failure.
        Phase 2: used exclusively by the research agent path."""
        from llm.adapters import complete_with_retry
        return complete_with_retry(
            self._adapter, system, user,
            temperature=0.2, max_tokens=max_tokens, timeout=timeout,
            task="research_agent")

    def _validate(self, raw: str, items: list,
                  truncated: bool,
                  contract_id: str = "legacy-v1",
                  grounding: str = "") -> ResearchResult:
        # The chat API wraps our JSON in an envelope; unwrap exactly
        # one level, then validate strictly. Anything else is
        # invalid output (never coerced, never trusted).
        #
        # Split contract: structural shape ALWAYS applies (types,
        # keys, sizes, id-set membership of item_ids). Semantic
        # floors (vocabularies, non-emptiness) apply ONLY under
        # "legacy-v1" (frozen, recorded in evidence); custom
        # contracts carry their own meaning.
        from llm.adapters import unwrap_model_json
        try:
            data = json.loads(unwrap_model_json(raw))
        except Exception:
            raise ResearchError("invalid-output")
        if not isinstance(data, dict):
            raise ResearchError("invalid-output")
        if "choices" in data:
            try:
                inner = data["choices"][0]["message"]["content"]
                data = json.loads(inner)
            except Exception:
                raise ResearchError("invalid-output")
            if not isinstance(data, dict):
                raise ResearchError("invalid-output")
        known = {_trace_id(it) for it in items}
        findings: list[Finding] = []
        raw_findings = data.get("findings")
        if not isinstance(raw_findings, list):
            raise ResearchError("invalid-output")
        # Empty findings is a legitimate outcome: no input item
        # met the skill rules. Analysis turns it into a clean
        # ineligible verdict (no-op stop) instead of the run
        # retrying a correct answer forever. Summary still required.
        for f in raw_findings[:MAX_FINDINGS]:
            if not isinstance(f, dict):
                raise ResearchError("invalid-output")
            kind = f.get("kind")
            conf = f.get("confidence")
            ids = f.get("item_ids")
            stmt = f.get("statement")
            if not isinstance(kind, str) or \
                    not isinstance(conf, str) or \
                    not isinstance(ids, list) or \
                    not all(isinstance(i, str) and i in known
                            for i in ids) or \
                    not isinstance(stmt, str):
                raise ResearchError("invalid-output")
            excerpt = f.get("excerpt", "")
            findings.append(Finding(
                statement=stmt.strip()[:500], kind=kind, confidence=conf,
                item_ids=list(ids),
                excerpt=excerpt[:300] if isinstance(excerpt, str)
                else ""))
        if contract_id == "legacy-v1":
            from research.legacy_contract import research_floors
            research_floors(data, known, (
                FACT, INFERENCE, HIGH, MEDIUM, LOW, MAX_FINDINGS,
                ResearchError))
        topics = data.get("topics", [])
        entities = data.get("entities", [])
        if not isinstance(topics, list) or not isinstance(entities, list) \
                or not all(isinstance(t, str) for t in topics) or \
                not all(isinstance(e, str) for e in entities):
            raise ResearchError("invalid-output")
        summary = data.get("summary", "")
        if not isinstance(summary, str):
            raise ResearchError("invalid-output")
        earliest, latest = _date_range(items)
        if grounding == "semantic":
            verify_fact_grounding(self._adapter, items, findings)
        return ResearchResult(
            summary=summary.strip()[:1000], findings=findings,
            topics=[t[:60] for t in topics[:10]],
            entities=[e[:60] for e in entities[:10]],
            item_ids=sorted(known),
            earliest_published=earliest, latest_published=latest,
            model=self.model,
            meta={"inputs": len(items), "truncated": truncated})
