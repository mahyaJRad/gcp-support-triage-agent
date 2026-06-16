"""Gemini Flash summarization via Vertex AI."""

from __future__ import annotations

from functools import lru_cache

from support_triage.config import CONFIG
from support_triage.data.preprocess import clean_html, truncate

GROUNDED_PROMPT = (
    "Summarize the following support ticket in ONE short paragraph of at most "
    "3 sentences (about 60 words). Keep it brief so the whole summary fits well "
    "within the response token limit and is never cut off mid-sentence. Use only "
    "information present in the ticket; if the resolution is unknown, say so. Do "
    "not invent fixes.\n\nTICKET:\n{ticket}\n"
)

# Cross-document synthesis: fuse several retrieved precedents into ONE brief.
CLUSTER_PROMPT = (
    "You are triaging a support ticket by reviewing several previously RESOLVED "
    "tickets that share tags with it. Write ONE brief of at most 4 sentences "
    "(about 80 words) covering (a) the common issue these precedents point to and "
    "(b) the likely direction of the fix. Ground every claim ONLY in the ticket "
    "text provided below and CITE the source ticket ids you rely on, like "
    "[id 123]. If the precedents are too few, unrelated, or do not actually "
    "contain a resolution, say the resolution is unknown and recommend escalating "
    "to a human engineer. Do not invent fixes, ticket ids, or any detail that is "
    "not in the provided text.\n\n"
    "INCOMING TICKET:\n{ticket}\n\n"
    "RESOLVED PRECEDENTS:\n{precedents}\n"
)

# Returned verbatim when retrieval found nothing - keeps the agent honest without
# spending a Gemini call.
NO_PRECEDENT_BRIEF = (
    "No sufficiently similar resolved tickets were found, so the resolution is "
    "unknown. Recommend escalating to a human engineer."
)

# Per-precedent body excerpt cap (chars) - bounds the prompt's token cost.
_EXCERPT_CHARS = 500


def _trim_to_last_sentence(text: str) -> str:
    """Drop a trailing partial sentence so we never store a mid-clause fragment.

    Safety net for the rare ticket whose thinking tokens exhaust the output
    budget (finish_reason=MAX_TOKENS). If no sentence-ending punctuation is
    present at all, return the text unchanged rather than emptying it.
    """
    if not text or text[-1] in ".!?":
        return text
    cut = max(text.rfind(c) for c in ".!?")
    return text[: cut + 1].rstrip() if cut != -1 else text


@lru_cache(maxsize=1)
def _model():
    """Initialize Vertex AI and build the Flash model once per process."""
    import vertexai
    from vertexai.generative_models import GenerativeModel

    vertexai.init(project=CONFIG.project_id, location=CONFIG.vertex_location)
    return GenerativeModel(CONFIG.gemini_model)


def summarize(text: str) -> str:
    """Return a grounded one-paragraph summary using Gemini Flash (temp 0.2)."""
    from vertexai.generative_models import GenerationConfig

    from support_triage.gcp import with_backoff

    # gemini-2.5-flash is a "thinking" model: reasoning tokens draw from the same
    # output budget, so a too-small cap truncates the answer mid-sentence. Typical
    # thinking is ~200-315 tokens but a few complex tickets spike toward ~1k, so we
    # give a generous cap; the prompt keeps the *answer* short and cheap, and
    # _trim_to_last_sentence guarantees clean output if a spike still truncates.
    resp = with_backoff(
        _model().generate_content,
        GROUNDED_PROMPT.format(ticket=text),
        generation_config=GenerationConfig(temperature=0.2, max_output_tokens=1536),
    )
    return _trim_to_last_sentence((resp.text or "").strip())


def _build_cluster_prompt(related: list[dict], ticket_text: str = "") -> str:
    """Render the cross-document synthesis prompt from the retrieved precedents.

    Pure (no network), so it is unit-testable offline. Each precedent contributes
    its id, title and a cleaned body excerpt; a missing body is labelled rather
    than dropped so the model can still cite the id.
    """
    blocks = []
    for r in related:
        excerpt = truncate(clean_html(r.get("body", "")), _EXCERPT_CHARS).strip()
        blocks.append(
            f"[id {r['id']}] {r.get('title', '').strip()}\n{excerpt or '(no body text available)'}"
        )
    return CLUSTER_PROMPT.format(
        ticket=truncate(ticket_text).strip() or "(not provided)",
        precedents="\n\n".join(blocks),
    )


def summarize_cluster(related: list[dict], ticket_text: str = "") -> str:
    """Synthesize several resolved tickets into one 'known issue and likely fix'
    brief that cites the source ticket ids.

    ``related`` is the output of the retrieval tool ([{id, title, ...}]); pass the
    incoming ``ticket_text`` so the brief is framed around the live issue. Bodies
    are fetched from the working corpus when the retrieval rows omit them. Returns
    a grounded, source-citing brief, or ``NO_PRECEDENT_BRIEF`` when ``related`` is
    empty - it never invents a fix.
    """
    if not related:
        return NO_PRECEDENT_BRIEF

    # Enrich with body text when retrieval returned ids/titles only.
    if not any(r.get("body") for r in related):
        from support_triage.graph.queries import fetch_bodies

        bodies = fetch_bodies([r["id"] for r in related])
        related = [{**r, "body": bodies.get(r["id"], "")} for r in related]

    from vertexai.generative_models import GenerationConfig

    from support_triage.gcp import with_backoff

    resp = with_backoff(
        _model().generate_content,
        _build_cluster_prompt(related, ticket_text),
        generation_config=GenerationConfig(temperature=0.2, max_output_tokens=1536),
    )
    return _trim_to_last_sentence((resp.text or "").strip())
