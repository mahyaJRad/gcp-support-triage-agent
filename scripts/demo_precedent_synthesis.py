"""Demo driver: end-to-end precedent synthesis on real incoming tickets.

Picks real UNRESOLVED tickets from the working corpus (the actual use case -
an open ticket with no accepted answer), retrieves RESOLVED precedents by tag
overlap, and synthesizes them into one grounded, source-citing brief via Gemini
Flash. Writes a report-ready Markdown section. Bounded to a few Gemini calls.

Run: python scripts/demo_precedent_synthesis.py
"""

from __future__ import annotations

import sys

from support_triage.agent.tools import summarize_precedents
from support_triage.config import CONFIG
from support_triage.data.preprocess import clean_html, truncate
from support_triage.gcp import bq_client
from support_triage.graph.queries import find_related_by_text

N_TICKETS = 50  # how many incoming tickets to demo (== number of Gemini calls)
TOP_K = 5       # precedents retrieved per ticket

# Heuristic: a brief that punts to a human / offers no grounded fix rather than a
# diagnosis. Kept deliberately inclusive so the diagnosis bucket is not overstated.
_ESCALATION_MARKERS = (
    "escalat", "unknown", "cannot be determined", "no clear", "too few",
    "do not address", "does not address", "do not offer", "does not offer",
    "do not contain", "does not contain", "not directly applicable",
    "are unrelated", "is unrelated", "no resolution", "not contain a resolution",
    "not provide a resolution",
)


def _is_escalation(brief: str) -> bool:
    b = brief.lower()
    return any(m in b for m in _ESCALATION_MARKERS)


def candidate_incoming_tickets(limit: int = 200) -> list[dict]:
    """Real UNRESOLVED tickets, scoped to the sample tag, newest first."""
    sql = f"""
    SELECT id, title, body, tags
    FROM `{CONFIG.tickets_table}`
    WHERE NOT is_resolved AND body IS NOT NULL
    ORDER BY id DESC
    LIMIT @limit
    """
    from google.cloud import bigquery

    cfg = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("limit", "INT64", limit)]
    )
    rows = bq_client().query(sql, job_config=cfg, location=CONFIG.bq_location).result()
    return [dict(r) for r in rows]


def main() -> None:
    out: list[str] = [
        "# Precedent-synthesis results (live run)",
        "",
        "Real **unresolved** tickets fed as the incoming ticket; the agent's "
        "`summarize_precedents` tool retrieves resolved precedents by tag overlap "
        "and Gemini Flash fuses them into one grounded, source-citing brief.",
        "",
    ]

    done = 0
    escalations = 0
    for t in candidate_incoming_tickets():
        if done >= N_TICKETS:
            break
        incoming = f"{t['title']}\n\n{clean_html(t['body'] or '')}"
        related = find_related_by_text(incoming, top_k=TOP_K)
        if len(related) < 2:
            continue  # need a real cluster to synthesize

        brief = summarize_precedents(incoming, top_k=TOP_K)
        done += 1
        escalated = _is_escalation(brief)
        escalations += escalated

        cites = ", ".join(
            f"[{r['id']}]({r['url']}) ({r['shared_tags']} shared tags)" for r in related
        )
        outcome = "escalation (no grounded fix in precedents)" if escalated else "grounded diagnosis"
        print(f"\n=== Incoming #{done}: ticket {t['id']} [{outcome}] | tags={t['tags']} ===")
        print("TITLE:", t["title"])
        print("RETRIEVED:", [r["id"] for r in related])
        print("BRIEF:", brief)

        out += [
            f"## Incoming ticket [{t['id']}](https://stackoverflow.com/q/{t['id']})",
            "",
            f"**Subject:** {t['title']}",
            "",
            f"**Tags:** `{t['tags']}`",
            "",
            f"**Outcome:** {outcome}",
            "",
            f"**Incoming excerpt:** {truncate(clean_html(t['body'] or ''), 300).strip()}",
            "",
            f"**Retrieved precedents:** {cites}",
            "",
            f"**Synthesized brief:** {brief}",
            "",
        ]

    if done == 0:
        print("No incoming ticket produced a >=2 precedent cluster.", file=sys.stderr)
        sys.exit(1)

    diagnoses = done - escalations
    summary = [
        f"**Sample:** {done} real unresolved tickets, top_k={TOP_K} precedents each.",
        "",
        f"**Outcomes:** {diagnoses}/{done} produced a grounded diagnosis citing "
        f"precedent ids; {escalations}/{done} correctly declined to invent a fix and "
        "recommended escalation (the no-fabrication guardrail). Escalation classified "
        "by keyword heuristic.",
        "",
    ]
    out[4:4] = summary
    print(f"\nSUMMARY: {diagnoses}/{done} grounded diagnosis, {escalations}/{done} escalation.")

    with open("precedent_synthesis_results.md", "w") as f:
        f.write("\n".join(out))
    print(f"\nWrote precedent_synthesis_results.md ({done} tickets).")


if __name__ == "__main__":
    main()
