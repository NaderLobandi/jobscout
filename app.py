"""JobScout Streamlit UI — profile intake, agent runs, and history.

Run:  streamlit run app.py

Same pipeline as the CLI (python -m src.orchestrator): the UI reuses the
identical MCP server, guardrails, and sub-agents, so both surfaces behave
the same. The HITL gate here is the Approve / Reject / Skip buttons —
JobScout still has no code path that submits an application anywhere.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import streamlit as st
import yaml
from dotenv import load_dotenv

from src.agents import MODEL, drafting_agent, insights_agent, scoring_agent
from src.archetype import guess_archetype
from src.contacts import find_contacts
from src.contacts import available as hunter_available
from src.cv_pipeline import generate_cv_pdf
from src.guardrails import PIIMasker, legitimacy_check
from src.insights import aggregate_dimension_gaps
from src.keyword_coverage import keyword_coverage
from src.intake import (DOCUMENTS_DIR, PROFILE_PATH, WRITING_SAMPLES_DIR,
                        extract_all_saved_documents, extract_profile_text,
                        extract_writing_samples_text, list_profile_documents,
                        list_writing_samples, load_profile)
from src.memory import Memory
from src import notion_sync
from src.orchestrator import (_explain_empty_filter, _relevance_rank,
                              deterministic_filter)
from src.pipeline import (MAX_SEARCH_ROUNDS, collect_new_jobs, fetch_jobs,
                          verify_liveness)
from src.records import Records

REPO_ROOT = Path(__file__).resolve().parent
CV_OUTPUT_DIR = REPO_ROOT / "output" / "cvs"
load_dotenv(REPO_ROOT / ".env")

st.set_page_config(page_title="JobScout", page_icon="🔭", layout="wide")

ALL_SOURCES = ["remoteok", "themuse", "remotive", "arbeitnow", "greenhouse",
               "lever", "ashby", "linkedin", "jsearch", "adzuna", "usajobs", "thejobsapi"]
REMOTE_PREFS = ["remote_or_hybrid", "remote_only", "hybrid", "onsite", "any"]
EMPLOYMENT_TYPES = ["full-time", "part-time", "internship", "contract"]
SENIORITY = ["junior", "mid", "senior", "staff"]
WEIGHT_DIMS = ["skills_match", "role_title_match", "industry_match",
               "location_match", "seniority_match"]

records = Records()
memory = Memory()


def _csv(text: str) -> list[str]:
    return [x.strip() for x in text.split(",") if x.strip()]


def score_badge(score: float, threshold: int) -> str:
    dot = "🟢" if score >= threshold else ("🟡" if score >= 50 else "🔴")
    return f"{dot} {score:.0f}"


_LEGITIMACY_ICON = {"suspicious": "🚩", "caution": "⚠️"}


def _legitimacy_tag(job: dict) -> str:
    """Icon for the card label — silent for high_confidence so the common
    case doesn't clutter every label with a checkmark."""
    tier = (job.get("legitimacy") or {}).get("tier")
    icon = _LEGITIMACY_ICON.get(tier)
    return f"{icon} {tier}  " if icon else ""


def _legitimacy_section(job: dict) -> None:
    """Block G detail: only rendered when there's actually something to
    say — high_confidence (the common case) shows nothing here at all."""
    legitimacy = job.get("legitimacy") or {}
    tier = legitimacy.get("tier")
    if tier not in ("caution", "suspicious"):
        return
    icon = _LEGITIMACY_ICON.get(tier, "")
    box = st.error if tier == "suspicious" else st.warning
    reasons = "\n".join(f"- {r}" for r in legitimacy.get("reasons", []))
    box(f"{icon} **Legitimacy check: {tier}** — a heuristic, not "
       f"certainty; use your own judgment.\n{reasons}")


def _source_label(job: dict) -> str:
    """Aggregator sources (jsearch) carry a distinct origin board in
    `publisher` — show it so Glassdoor/Indeed listings are identifiable."""
    src = job.get("source", "")
    pub = job.get("publisher")
    return f"{src} ({pub})" if pub else src


def _cv_download_button(job: dict, record: dict, key: str) -> None:
    """Reads the tailored CV back off disk for the download button — the
    PDF itself isn't kept in Records (large binary; a path is enough)."""
    path = record.get("cv_pdf_path")
    if not path:
        return
    try:
        pdf_bytes = Path(path).read_bytes()
    except FileNotFoundError:
        st.caption("📎 Tailored CV was generated but the file is missing "
                  "on disk now (moved or cleaned up).")
        return
    file_name = f"CV_{job.get('company', 'role')}.pdf".replace(" ", "_")
    st.download_button("📎 Download tailored ATS CV (PDF)", data=pdf_bytes,
                       file_name=file_name, mime="application/pdf", key=key)


def _contacts_section(job: dict, record: dict, key: str) -> None:
    """Recruiter/HR contact lookup via Hunter.io — third-party PII, so
    opt-in (HUNTER_API_KEY) and display-only: JobScout never messages
    anyone. contacts=[] (searched, found nothing) is shown distinctly
    from never having searched at all."""
    if not hunter_available():
        return
    if "contacts" in record:
        contacts = record["contacts"]
        if not contacts:
            st.caption("📇 No contacts found for this company via Hunter.io.")
            return
        st.markdown("**📇 Contacts found** (via Hunter.io — verify before reaching out)")
        for c in contacts:
            label = c.get("name") or "(name unknown)"
            role = f" — {c['position']}" if c.get("position") else ""
            conf = f" · confidence {c['confidence']}%" if c.get("confidence") else ""
            st.caption(f"{label}{role} · {c['email']}{conf}")
            links = []
            if c.get("linkedin"):
                links.append(f"[LinkedIn]({c['linkedin']})")
            links += [f"[source]({s})" for s in c.get("sources", [])]
            if links:
                st.caption(" · ".join(links))
        return
    if st.button("🔍 Find contacts", key=key,
                 help="Looks up recruiter/HR contacts at this company via "
                      "Hunter.io. Shown for you to reach out to yourself — "
                      "JobScout never contacts anyone on its own."):
        with st.spinner("Searching Hunter.io for recruiter/HR contacts…"):
            found = find_contacts(job.get("company", ""), job.get("title", ""))
        records.upsert(job, contacts=found)
        st.rerun()


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------

def _goto_history(focus: str | None = None) -> None:
    """Jump to the History page, optionally landing on one decision tab.
    Runs as a button callback, not inline: session_state for a widget key
    can only be assigned before that widget is instantiated, and the nav
    radio is already on screen by the time the button is clicked."""
    st.session_state["nav"] = "📚 History"
    if focus:
        st.session_state["history_focus"] = focus


def _clickable_metric(label: str, value: int, name: str,
                      focus: str | None, hint: str) -> None:
    """A stat that IS its own link into History. st.metric takes no
    on_click, so a real (accessible, keyboard-reachable) button is laid
    over it and made invisible — the metric stays a metric, while the whole
    card becomes the click target."""
    with st.container(key=f"stat_{name}"):
        st.metric(label, value)
        st.button(hint, key=f"goto_{name}", on_click=_goto_history,
                  args=(focus,))


with st.sidebar:
    st.title("🔭 JobScout")
    st.caption("Personal job-search concierge agent. Searches, scores, and "
               "drafts — **you** decide and apply.")
    page = st.radio("Navigate", ["👤 Profile", "🚀 Run JobScout", "📚 History"],
                    label_visibility="collapsed", key="nav")
    st.divider()
    # Reviewed spans every decision, so it opens History as-is rather than
    # forcing one tab; Approved lands on its own bucket.
    _clickable_metric("Jobs reviewed", memory.seen_count, "reviewed",
                      None, "Show all reviewed jobs")
    _clickable_metric("Approved", memory.approved_count, "approved",
                      "approved", "Show approved jobs")
    st.html("""
        <style>
        [class*="st-key-stat_"] { position: relative; }
        [class*="st-key-stat_"]:hover [data-testid="stMetricValue"] {
            text-decoration: underline;
        }
        /* Lift the button's OWN wrapper (st-key-goto_* sits on the element
           container, which holds its own place in the stacking order).
           Positioning only the inner .stButton leaves the wrapper behind
           the metric, so clicks land on the metric and go nowhere. */
        [class*="st-key-stat_"] [class*="st-key-goto_"] {
            position: absolute; inset: 0; z-index: 2;
        }
        [class*="st-key-stat_"] [class*="st-key-goto_"] button {
            width: 100%; height: 100%; opacity: 0; cursor: pointer;
        }
        </style>""")
    st.caption(f"Model: `{MODEL}`")
    st.caption("Audit trail: `logs/audit.jsonl`")


# ---------------------------------------------------------------------------
# Page 1 — Profile
# ---------------------------------------------------------------------------

def page_profile() -> None:
    st.header("👤 Your profile")
    st.caption("Everything stays local (`profile/profile.yaml`, gitignored). "
               "Your name, email, and phone are masked with placeholders "
               "before any text reaches the LLM.")

    existing = load_profile() or {}
    cand = existing.get("candidate", {})
    prefs = existing.get("preferences", {})
    weights = existing.get("weights", {})
    sources = existing.get("sources", {})

    with st.form("profile_form"):
        st.subheader("About you")
        c1, c2, c3 = st.columns(3)
        name = c1.text_input("Full name", cand.get("name", ""))
        email = c2.text_input("Email", cand.get("email", ""))
        phone = c3.text_input("Phone", cand.get("phone", ""))
        summary = st.text_area("One-line summary of yourself (optional)",
                               cand.get("summary", ""), height=68)
        style_options = ["", "direct", "collaborative", "enthusiastic"]
        communication_style = st.selectbox(
            "Cover letter tone (optional)", style_options,
            index=style_options.index(cand.get("communication_style", ""))
            if cand.get("communication_style", "") in style_options else 0,
            help="Calibrates the drafting agent's tone. Blank = natural, "
                 "confident default. Overridden by a learned voice profile "
                 "if you upload writing samples below — a real learned "
                 "style beats a coarse preset.")

        resume_file = st.file_uploader("Resume (PDF)", type=["pdf"])
        current_resume = REPO_ROOT / "profile" / "resume.pdf"
        if current_resume.exists():
            st.caption(f"✅ Current resume on file: `{current_resume.name}` "
                       "(upload to replace)")

        extra_docs = st.file_uploader(
            "Additional documents (optional) — LinkedIn export, past cover "
            "letters, reference letters",
            type=["pdf", "txt", "md"], accept_multiple_files=True,
            help="Combined with your resume for richer grounding when "
                 "analyzing your skills. PII-masked the same way. A "
                 "reference letter's AUTHOR isn't detected as third-party "
                 "PII — redact their name yourself first if that matters "
                 "to you.")
        existing_docs = list_profile_documents()
        if existing_docs:
            st.caption(f"📎 Already on file: {', '.join(existing_docs)} "
                       "(uploads add to this list, don't replace it)")

        writing_samples = st.file_uploader(
            "Writing samples (optional) — past cover letters, emails, "
            "anything in your own voice",
            type=["pdf", "txt", "md"], accept_multiple_files=True,
            help="Used ONLY to learn your writing style (sentence rhythm, "
                 "formality, vocabulary) so drafted cover letters and "
                 "tailored CVs sound like you — never to extract facts or "
                 "claims (that's what the resume/documents above are "
                 "for). PII-masked the same way. Leave empty to use the "
                 "Cover letter tone preset below instead.")
        existing_samples = list_writing_samples()
        if existing_samples:
            st.caption(f"🎙️ Already on file: {', '.join(existing_samples)} "
                       "(uploads add to this list, don't replace it)")

        st.subheader("What you're looking for")
        c1, c2 = st.columns(2)
        target_roles = c1.text_input(
            "Target roles (comma-separated)",
            ", ".join(prefs.get("target_roles", ["Machine Learning Engineer"])))
        locations = c2.text_input(
            "Locations (comma-separated)",
            ", ".join(prefs.get("locations", ["Remote US"])))
        strict_keywords_pref = st.checkbox(
            "🎯 Match role titles exactly (strict) — fewer, tighter results",
            value=bool(prefs.get("strict_keyword_match", False)),
            help="Off by default. Normally JobScout broadens each target "
                 "role to surface far more postings — 'Machine Learning "
                 "Engineer' also matches 'ML Engineer', 'Machine Learning "
                 "Scientist', etc. — and lets the scorer rank relevance. "
                 "Exact-phrase titles alone match almost nothing on real "
                 "boards, so leave this OFF unless you're getting too much "
                 "noise and want only verbatim title matches.")
        c1, c2, c3 = st.columns(3)
        employment_types = c1.multiselect(
            "Employment types", EMPLOYMENT_TYPES,
            default=[t for t in prefs.get("employment_types", ["full-time"])
                     if t in EMPLOYMENT_TYPES])
        seniority = c2.multiselect(
            "Seniority", SENIORITY,
            default=[s for s in prefs.get("seniority", ["mid", "senior"])
                     if s in SENIORITY])
        remote_pref = c3.selectbox(
            "Remote preference", REMOTE_PREFS,
            index=REMOTE_PREFS.index(prefs.get("remote_preference",
                                               "remote_or_hybrid"))
            if prefs.get("remote_preference") in REMOTE_PREFS else 0)
        c1, c2 = st.columns(2)
        industries = c1.text_input("Preferred industries (comma-separated)",
                                   ", ".join(prefs.get("industries", ["AI/ML"])))
        salary_floor = c2.number_input("Salary floor USD (0 = ignore)",
                                       min_value=0, step=5000,
                                       value=int(prefs.get("salary_floor_usd", 0)))
        max_posting_age = st.number_input(
            "Only show postings from the last N days (0 = ignore)",
            min_value=0, step=1,
            value=int(prefs.get("max_posting_age_days") or 0),
            help="Deterministic filter, applied before any LLM call. "
                 "Postings with no stated date are dropped when this is "
                 "set — an unstated date isn't a reliable 'recent enough.'")
        verify_liveness_pref = st.checkbox(
            "🔎 Also verify postings are still live with a headless "
            "browser (Playwright, opt-in)",
            value=bool(prefs.get("verify_liveness", False)),
            help="Catches postings that return HTTP 200 but actually say "
                 "'no longer accepting applications' — something the "
                 "posting-age filter above can't see. Requires `pip "
                 "install playwright && playwright install chromium`. "
                 "Only checked on jobs about to be scored, not every "
                 "search result, and fails open (never wrongly drops a "
                 "job it couldn't verify) — but it does load each "
                 "posting's page in a real browser, which is slower than "
                 "everything else JobScout does and is a heavier-weight "
                 "check than a plain API call.")
        drop_suspicious_pref = st.checkbox(
            "🚩 Auto-drop postings flagged 'suspicious' by the ghost-job/"
            "scam check (Block G)",
            value=bool(prefs.get("drop_suspicious_postings", False)),
            help="Off by default: flagged postings are shown with a badge "
                 "and their reasons, not hidden, since it's a heuristic "
                 "that can misfire — better to let you judge one flagged "
                 "posting than silently remove a real job. Turn this on "
                 "only if you'd rather never see 'suspicious'-tier "
                 "postings at all. 'Caution'-tier postings are always "
                 "shown regardless.")
        c1, c2 = st.columns(2)
        must_haves = c1.text_input("Must-haves (comma-separated, optional)",
                                   ", ".join(prefs.get("must_haves", [])))
        dealbreakers = c2.text_input(
            "Dealbreakers (comma-separated, optional)",
            ", ".join(prefs.get("dealbreakers", [])),
            help="Deterministic filter — jobs containing these phrases are "
                 "dropped before any LLM call.")

        st.subheader("Scoring")
        st.caption("Relative importance of each dimension (auto-normalized "
                   "to sum to 1.0). The weighted total is computed in code, "
                   "never by the LLM.")
        cols = st.columns(len(WEIGHT_DIMS))
        raw_weights = {}
        defaults = {"skills_match": 40, "role_title_match": 20,
                    "industry_match": 15, "location_match": 15,
                    "seniority_match": 10}
        for col, dim in zip(cols, WEIGHT_DIMS):
            raw_weights[dim] = col.slider(
                dim.replace("_", " "), 0, 100,
                int(weights.get(dim, defaults[dim] / 100) * 100))
        draft_threshold = st.slider(
            "Draft threshold — jobs scoring at or above this get a drafted "
            "application package", 0, 100,
            int(existing.get("draft_threshold", 70)))

        st.subheader("Job sources")
        enabled = st.multiselect(
            "Enabled boards", ALL_SOURCES,
            default=[s for s in sources.get(
                "enabled", ["remoteok", "themuse", "remotive", "arbeitnow",
                            "greenhouse", "lever", "ashby"]) if s in ALL_SOURCES],
            help="JSearch (Google for Jobs — includes Indeed/Glassdoor "
                 "postings), Adzuna, and USAJOBS also need free API keys "
                 "in .env")
        jobs_api_mode = st.selectbox(
            "The Jobs API (only when enabled above)", ["demo", "account"],
            index=1 if sources.get("thejobsapi_mode") == "account" else 0,
            format_func={"demo": "Try with free sample jobs",
                         "account": "Connect your account"}.get,
            help="The daily US sample needs no key. Account searches use "
                 "THEJOBSAPI_KEY from .env and count toward your plan.")
        gh_companies = st.text_input(
            "Greenhouse companies to watch (board tokens, comma-separated)",
            ", ".join(sources.get("greenhouse_companies", ["anthropic"])))
        c1, c2 = st.columns(2)
        lever_companies = c1.text_input(
            "Lever companies to watch (board tokens, comma-separated)",
            ", ".join(sources.get("lever_companies", [])),
            help="Startup-heavy ATS. Postings label internships explicitly, "
                 "so JobScout detects them exactly instead of guessing.")
        ashby_companies = c2.text_input(
            "Ashby companies to watch (org names, comma-separated)",
            ", ".join(sources.get("ashby_companies", [])),
            help="The dominant ATS among recent YC-batch startups — good "
                 "coverage if you're hunting for internships there.")

        st.warning(
            "⚠️ **LinkedIn is different from every other source.** It has no "
            "official jobs API; JobScout can only reach it through LinkedIn's "
            "public no-login guest endpoint, and automated access to it "
            "violates LinkedIn's User Agreement. JobScout minimizes the risk "
            "— no login or cookies ever touch LinkedIn, requests are few and "
            "slow, and any rate-limit response stops all LinkedIn traffic "
            "for the run — but the ToS risk cannot be reduced to zero. "
            "Enabling it above does nothing until you also accept this here.")
        linkedin_ack = st.checkbox(
            "I understand automated access violates LinkedIn's ToS and I "
            "enable the LinkedIn source at my own risk",
            value=bool(sources.get("linkedin_tos_acknowledged", False)))

        saved = st.form_submit_button("💾 Save profile", type="primary")

    if saved:
        total = sum(raw_weights.values()) or 1
        profile = {
            "candidate": {
                "name": name, "email": email, "phone": phone,
                "resume_path": "./profile/resume.pdf", "summary": summary,
                "communication_style": communication_style,
            },
            "preferences": {
                "employment_types": employment_types or ["full-time"],
                "target_roles": _csv(target_roles),
                "strict_keyword_match": bool(strict_keywords_pref),
                "seniority": seniority,
                "industries": _csv(industries),
                "locations": _csv(locations),
                "remote_preference": remote_pref,
                "salary_floor_usd": int(salary_floor),
                "max_posting_age_days": int(max_posting_age) or None,
                "verify_liveness": bool(verify_liveness_pref),
                "drop_suspicious_postings": bool(drop_suspicious_pref),
                "visa_sponsorship_required": bool(
                    prefs.get("visa_sponsorship_required", False)),
                "must_haves": _csv(must_haves),
                "dealbreakers": _csv(dealbreakers),
            },
            "weights": {d: round(v / total, 4) for d, v in raw_weights.items()},
            "draft_threshold": int(draft_threshold),
            "sources": {
                "enabled": enabled,
                "thejobsapi_mode": jobs_api_mode,
                "greenhouse_companies": _csv(gh_companies),
                "lever_companies": _csv(lever_companies),
                "ashby_companies": _csv(ashby_companies),
                "linkedin_tos_acknowledged": bool(linkedin_ack),
            },
        }
        if resume_file is not None:
            current_resume.parent.mkdir(exist_ok=True)
            current_resume.write_bytes(resume_file.getvalue())
        if extra_docs:
            DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
            for f in extra_docs:
                # sanitize: strip any path component from the browser-supplied
                # filename before writing, so an upload can't traverse out of
                # profile/documents/
                safe_name = Path(f.name).name
                if safe_name:
                    (DOCUMENTS_DIR / safe_name).write_bytes(f.getvalue())
        if writing_samples:
            WRITING_SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
            for f in writing_samples:
                safe_name = Path(f.name).name
                if safe_name:
                    (WRITING_SAMPLES_DIR / safe_name).write_bytes(f.getvalue())
        PROFILE_PATH.parent.mkdir(exist_ok=True)
        PROFILE_PATH.write_text(yaml.safe_dump(profile, sort_keys=False))
        # A changed resume/profile/documents/samples invalidates the caches
        st.session_state.pop("skills_profile", None)
        st.session_state.pop("voice_profile", None)
        st.success(f"Profile saved to `{PROFILE_PATH.relative_to(REPO_ROOT)}` "
                   "(gitignored). Head to **🚀 Run JobScout**.")
        if "linkedin" in enabled and not linkedin_ack:
            st.error("LinkedIn is in your enabled boards but the ToS-risk "
                     "acknowledgment box is unchecked — LinkedIn will stay "
                     "OFF until you check it and re-save.")

    st.divider()
    with st.expander("🔍 Preview PDF text extraction"):
        st.caption("Runs the same extraction used before scoring, on whatever "
                   "resume/documents are currently saved — catches a scanned "
                   "or image-only PDF with no real text layer before it "
                   "silently produces an empty or garbled profile.")
        if st.button("Extract now"):
            extracted = extract_all_saved_documents()
            if not extracted.strip():
                st.warning("No text extracted. Either no resume/documents are "
                           "saved yet, or the PDF has no selectable text layer "
                           "(common with scanned/image-only PDFs) — try "
                           "re-exporting it from a text editor instead.")
            else:
                st.text_area("Extracted text", extracted, height=300)
                st.caption(f"{len(extracted)} characters extracted.")


# ---------------------------------------------------------------------------
# Page 2 — Run
# ---------------------------------------------------------------------------

def _draft_for(package: dict, masker: PIIMasker, skills_profile: str,
               profile: dict, communication_style: str = "",
               voice_profile: str = "") -> None:
    job = package["job"]
    client = st.session_state["client"]
    with st.spinner(f"Drafting application package for {job['title']}…"):
        drafts = drafting_agent.draft_package(client, skills_profile, job,
                                              package, communication_style,
                                              voice_profile)
    with st.spinner("Second pass: reviewing the draft for a fresh critique…"):
        review = drafting_agent.review_draft(
            client, skills_profile, job, drafts["cover_letter"],
            communication_style, voice_profile)
        # SECURITY: unmask ONLY here — final local render for human eyes;
        # the unmasked text never goes back through the model.
        drafts["cover_letter"] = masker.unmask(review["revised_cover_letter"])
        drafts["review_notes"] = review["revision_summary"]
        drafts["review_issues"] = review["issues_found"]
        drafts["keyword_coverage"] = keyword_coverage(job, drafts["cover_letter"])
    with st.spinner("Tailoring an ATS-optimized CV…"):
        try:
            resume_text = masker.mask(extract_profile_text(profile))
            drafts["cv_pdf_path"] = generate_cv_pdf(
                client, resume_text, skills_profile, job,
                profile.get("candidate", {}), masker, CV_OUTPUT_DIR,
                voice_profile)
        except Exception as exc:
            st.warning(f"Cover letter ready, but CV generation failed: {exc}")
    records.upsert(job, drafts=drafts)
    st.rerun()


def _decide(job: dict, decision: str) -> None:
    records.upsert(job, decision=decision)
    memory.mark_seen(job["id"], job["title"], decision)
    st.rerun()


def render_package(package: dict, threshold: int, masker: PIIMasker,
                   skills_profile: str, profile: dict,
                   communication_style: str = "", voice_profile: str = "") -> None:
    job = package["job"]
    record = records.get(job["id"]) or {}
    decision = record.get("decision")
    badge = {"approved": "✅ approved", "rejected": "❌ rejected",
             "skipped": "⏭ skipped"}.get(decision, "")
    tag = f"🏷️ {job['archetype']}  " if job.get("archetype") else ""
    legitimacy_tag = _legitimacy_tag(job)
    label = (f"{score_badge(package['score'], threshold)} — "
             f"**{job['title']}** @ {job['company']}  {tag}{legitimacy_tag}{badge}")

    with st.expander(label, expanded=package["score"] >= threshold and not decision):
        _legitimacy_section(job)
        meta, dims = st.columns([1, 2])
        with meta:
            st.markdown(f"**{job['company']}**")
            st.caption(f"{job['location'] or '—'} · {job['remote']} · "
                       f"via {_source_label(job)}")
            st.link_button("Open job posting ↗", job["url"])
            st.metric("Weighted score", f"{package['score']:.0f}/100")
        with dims:
            for dim, d in package["dimensions"].items():
                # structured outputs can't enforce a 0-100 range, so clamp
                # before st.progress (which raises outside [0, 1])
                clamped = max(0, min(int(d["score"]), 100))
                st.progress(clamped / 100,
                            text=f"**{dim.replace('_', ' ')} — {d['score']}**"
                                 f"  ·  {d['reason']}")
        st.markdown(f"*{package['summary']}*")
        st.divider()

        _contacts_section(job, record, key=f"contacts_{job['id']}")

        # Draft package (auto-suggested above threshold; on-demand below)
        if record.get("cover_letter"):
            st.text_area("✉️ Cover letter (edit before sending)",
                         record["cover_letter"], height=320,
                         key=f"letter_{job['id']}")
            st.markdown("**📄 Suggested resume tweaks**")
            st.markdown(record.get("resume_tweaks", ""))
            if record.get("review_notes"):
                with st.expander("🔍 Reviewer notes (second-pass critique)"):
                    st.caption(record["review_notes"])
                    for issue in record.get("review_issues") or []:
                        st.markdown(f"- **{issue['category'].replace('_', ' ')}** "
                                    f"— {issue['detail']}")
            kw = record.get("keyword_coverage")
            if kw and (kw["covered"] or kw["missing"]):
                total = len(kw["covered"]) + len(kw["missing"])
                st.caption(f"🔑 Keyword coverage: {len(kw['covered'])}/{total}")
                c1, c2 = st.columns(2)
                c1.markdown("✅ " + (", ".join(kw["covered"]) or "—"))
                c2.markdown("⚠️ " + (", ".join(kw["missing"]) or "—"))
            _cv_download_button(job, record, key=f"cv_{job['id']}")
        else:
            hint = ("" if package["score"] >= threshold else
                    " (below your draft threshold — drafting is optional)")
            if st.button(f"✍️ Draft cover letter + resume tweaks{hint}",
                         key=f"draft_{job['id']}"):
                _draft_for(package, masker, skills_profile, profile,
                          communication_style, voice_profile)

        # HITL gate — the human decides; JobScout never submits.
        st.info("🔒 JobScout never submits applications. If you approve, "
                "apply manually at the job URL above.")
        c1, c2, c3, _ = st.columns([1, 1, 1, 3])
        if c1.button("✅ Approve", key=f"approve_{job['id']}",
                     type="primary", disabled=decision == "approved"):
            _decide(job, "approved")
        if c2.button("❌ Reject", key=f"reject_{job['id']}",
                     disabled=decision == "rejected"):
            _decide(job, "rejected")
        if c3.button("⏭ Skip", key=f"skip_{job['id']}",
                     disabled=decision == "skipped"):
            _decide(job, "skipped")


def page_run() -> None:
    st.header("🚀 Run JobScout")
    profile = load_profile()
    if profile is None:
        st.warning("No profile yet — create one on the **👤 Profile** page first.")
        return
    if not os.getenv("ANTHROPIC_API_KEY"):
        st.error("`ANTHROPIC_API_KEY` is not set. Add it to `.env` "
                 "(see `.env.example`), then restart the app.")
        return

    prefs = profile.get("preferences", {})
    threshold = int(profile.get("draft_threshold", 70))
    st.caption(f"Searching for **{', '.join(prefs.get('target_roles', []))}** "
               f"across **{', '.join(profile.get('sources', {}).get('enabled', []))}** "
               f"· draft threshold **{threshold}**")

    c1, c2, c3 = st.columns([1, 1, 1])
    max_score = c1.number_input(
        "Jobs to score (target & cost cap)", 1, 40, 6,
        help="The search is outcome-driven: it keeps deepening (keyword "
             "rotation and further pages, up to 3 rounds) until this many "
             "NEW jobs survive the deterministic filters — not just "
             "however many one fixed fetch happens to yield.")
    min_matches = c2.number_input(
        f"Stop early once this many ≥ {threshold} found (0 = off)",
        0, 20, 0,
        help="Keeps scoring more jobs, up to the cost cap above, instead "
             "of stopping after a fixed batch.")
    run = c3.button("🔎 Search & score", type="primary", width="stretch")

    if run:
        cand = profile.get("candidate", {})
        masker = PIIMasker(name=cand.get("name", ""),
                           email=cand.get("email", ""),
                           phone=cand.get("phone", ""),
                           address=cand.get("address", ""))
        from anthropic import Anthropic
        st.session_state["client"] = Anthropic()

        with st.status("Running the agent pipeline…", expanded=True) as status:
            target = int(max_score)
            st.write(f"🔎 Searching job boards via MCP — deepening until "
                     f"**{target}** new jobs found (up to "
                     f"{MAX_SEARCH_ROUNDS} rounds)…")

            # Deterministic filters run inside each round, so the loop
            # deepens on the OUTCOME (new jobs worth scoring), not on raw
            # fetch counts. Drop reasons accumulate across rounds for the
            # empty-result explainer.
            total_dropped: dict[str, int] = {}

            def _keep(fresh: list[dict]) -> list[dict]:
                kept, dropped = deterministic_filter(fresh, profile, memory)
                for k, v in dropped.items():
                    total_dropped[k] = total_dropped.get(k, 0) + v
                return kept

            def _narrate(page, found, kept_round, kept_total):
                st.write(f"Round {page}: **{found}** found → "
                         f"**{kept_round}** new kept "
                         f"({kept_total}/{target}).")

            jobs = collect_new_jobs(
                lambda p: fetch_jobs(profile, page=p),
                _keep, target=target, on_round=_narrate)
            if not jobs:
                status.update(label="Nothing new to review", state="complete")
                st.session_state["scored"] = []
                st.warning(_explain_empty_filter(total_dropped, profile))
                return

            archetypes_config = profile.get("archetypes")
            past_entries = records.all()
            for job in jobs:
                job["archetype"] = guess_archetype(
                    f"{job['title']} {job['description']}", archetypes_config)
                job["legitimacy"] = legitimacy_check(job, past_entries)

            if prefs.get("drop_suspicious_postings"):
                before = len(jobs)
                jobs = [j for j in jobs
                       if j["legitimacy"]["tier"] != "suspicious"]
                if before - len(jobs):
                    st.write(f"Dropped **{before - len(jobs)}** posting(s) "
                            "flagged suspicious (Block G legitimacy check).")
                if not jobs:
                    status.update(label="Nothing left after the legitimacy "
                                  "filter", state="complete")
                    st.session_state["scored"] = []
                    st.warning("Nothing left after the legitimacy filter — "
                              "try disabling it on the Profile page to "
                              "review flagged postings yourself.")
                    return

            jobs.sort(key=lambda j: _relevance_rank(
                j, prefs.get("target_roles", [])), reverse=True)
            to_score = jobs[:int(max_score)]

            if prefs.get("verify_liveness"):
                st.write("🔎 Verifying postings are still live (Playwright)…")
                to_score, dead_count = verify_liveness(to_score)
                if dead_count:
                    st.write(f"Dropped **{dead_count}** posting(s) that "
                            "appear closed/filled/expired.")

            if "skills_profile" not in st.session_state:
                st.write("🧠 Analyzing your resume + supplementary "
                        "documents (PII-masked)…")
                resume_text = masker.mask(extract_profile_text(profile))
                summary = masker.mask(cand.get("summary", ""))
                st.session_state["skills_profile"] = scoring_agent.analyze_resume(
                    st.session_state["client"], resume_text, summary)

            if "voice_profile" not in st.session_state:
                samples_text = masker.mask(extract_writing_samples_text())
                st.session_state["voice_profile"] = ""
                if samples_text:
                    st.write("🎙️ Learning your writing style from uploaded "
                            "samples (PII-masked)…")
                    st.session_state["voice_profile"] = \
                        scoring_agent.extract_voice_profile(
                            st.session_state["client"], samples_text)

            goal = f", stopping early at {int(min_matches)} matches" if min_matches else ""
            st.write(f"⚖️ Scoring up to {len(to_score)} jobs{goal}…")
            bar = st.progress(0.0)
            scored = []
            hits = 0
            for i, job in enumerate(to_score):
                try:
                    result = scoring_agent.score_job(
                        st.session_state["client"],
                        st.session_state["skills_profile"],
                        prefs, job, profile.get("weights", {}))
                except Exception as exc:  # one bad job must not kill the run
                    st.write(f"⚠️ Scoring failed for {job['title']!r}: {exc}")
                    continue
                package = {"job": job, **result}
                scored.append(package)
                records.upsert(job, scoring=result)
                memory.mark_seen(job["id"], job["title"], "scored")
                bar.progress((i + 1) / len(to_score),
                             text=f"{result['score']:.0f} — {job['title']}")
                if result["score"] >= threshold:
                    hits += 1
                    if min_matches and hits >= int(min_matches):
                        st.write(f"✅ Reached the goal: {hits} matches "
                                f"≥ {threshold} after scoring {len(scored)}.")
                        break
            if min_matches and hits < int(min_matches):
                st.warning(
                    f"Only {hits}/{int(min_matches)} matches ≥ {threshold} "
                    f"after scoring all {len(scored)} available jobs (capped "
                    "by the cost cap above). Raise the cost cap, broaden "
                    "target roles/locations, or loosen the posting-age "
                    "limit on the Profile page to find more.")

            scored.sort(key=lambda p: p["score"], reverse=True)
            st.session_state["scored"] = scored
            st.session_state["masker_fields"] = {
                "name": cand.get("name", ""), "email": cand.get("email", ""),
                "phone": cand.get("phone", ""), "address": cand.get("address", ""),
            }
            status.update(label="Pipeline complete ✅", state="complete",
                          expanded=False)

    scored = st.session_state.get("scored")
    if not scored:
        return

    matches = sum(1 for p in scored if p["score"] >= threshold)
    m1, m2, m3 = st.columns(3)
    m1.metric("Jobs scored", len(scored))
    m2.metric(f"Matches ≥ {threshold}", matches)
    m3.metric("Top score", f"{scored[0]['score']:.0f}" if scored else "—")

    masker = PIIMasker(**st.session_state.get("masker_fields", {}))
    if "client" not in st.session_state:
        from anthropic import Anthropic
        st.session_state["client"] = Anthropic()
    communication_style = profile.get("candidate", {}).get("communication_style", "")
    for package in scored:
        render_package(package, threshold, masker,
                       st.session_state.get("skills_profile", ""), profile,
                       communication_style, st.session_state.get("voice_profile", ""))


# ---------------------------------------------------------------------------
# Page 3 — History
# ---------------------------------------------------------------------------

def render_skill_gaps(entries: list[dict]) -> None:
    """Recurring dimension gaps across every job ever scored — pure
    aggregation, no LLM call, always available for free. The narrative
    suggestion below it is a separate, explicit, on-demand LLM call."""
    gaps = aggregate_dimension_gaps(entries)
    if not gaps:
        return
    st.subheader("📈 Recurring gaps")
    st.caption("Where your scores consistently land, across every job "
              "JobScout has ever scored for you.")
    for row in gaps:
        clamped = max(0, min(int(row["avg_score"]), 100))
        st.progress(clamped / 100,
                   text=f"**{row['dimension'].replace('_', ' ')} — "
                        f"{row['avg_score']}/100 avg**  ·  scored on "
                        f"{row['count']} jobs  ·  weakest link in "
                        f"{row['weakest_count']} of them")

    worst = gaps[0]
    if st.button(f"🎯 Get suggestions for {worst['dimension'].replace('_', ' ')}",
                key="suggest_focus"):
        if "client" not in st.session_state:
            from anthropic import Anthropic
            st.session_state["client"] = Anthropic()
        with st.spinner("Thinking about what would actually move this number…"):
            suggestion = insights_agent.suggest_focus(st.session_state["client"], worst)
        st.info(suggestion)


DECISION_CATEGORIES = [
    ("undecided", "🕓 Undecided"), ("approved", "✅ Approved"),
    ("rejected", "❌ Rejected"), ("skipped", "⏭ Skipped"),
]


SORT_FIELDS = {
    # Leading "has a value" flag keeps records missing the field grouped at
    # the bottom on the default (descending) view instead of masquerading
    # as a zero score / oldest posting.
    "Match rating": lambda e: (e.get("score") is not None, e.get("score") or 0),
    # posted_at is a stored ISO-8601 string, so plain string order IS
    # chronological order — no parsing needed.
    "Date posted": lambda e: (bool(e["job"].get("posted_at")),
                              e["job"].get("posted_at") or ""),
}


def _history_decide(job: dict, decision: str) -> None:
    records.upsert(job, decision=decision)
    memory.mark_seen(job["id"], job["title"], decision)
    st.rerun()


def render_history_entry(e: dict) -> None:
    """One record's full detail — score breakdown, draft, and Approve /
    Reject / Skip. Same decide buttons as the Run page, so a job you left
    undecided there isn't stranded once its buttons scroll out of that
    session — you can always come back and decide from here."""
    job = e["job"]
    score = e.get("score")
    decision = e.get("decision") or "undecided"
    badge = {"approved": "✅ approved", "rejected": "❌ rejected",
             "skipped": "⏭ skipped"}.get(decision, "🕓 undecided")
    score_label = f"{score:.0f}/100" if score is not None else "—"
    tag = f"🏷️ {job['archetype']}  " if job.get("archetype") else ""
    legitimacy_tag = _legitimacy_tag(job)
    with st.expander(f"{score_label} — **{job['title']}** @ "
                     f"{job['company']}  {tag}{legitimacy_tag}{badge}"):
        _legitimacy_section(job)
        meta, dims = st.columns([1, 2])
        with meta:
            st.caption(f"{job.get('location') or '—'} · "
                      f"{job.get('remote', '')} · via {_source_label(job)}")
            st.link_button("Open job posting ↗", job["url"],
                           key=f"hist_link_{job['id']}")
            st.metric("Weighted score", score_label)
            st.caption(f"Decision: **{decision}**")
            if e.get("decided_at"):
                st.caption(f"Date applied: {e['decided_at'][:10]}")
        with dims:
            for dim, d in (e.get("dimensions") or {}).items():
                clamped = max(0, min(int(d["score"]), 100))
                st.progress(clamped / 100,
                           text=f"**{dim.replace('_', ' ')} — {d['score']}**"
                                f"  ·  {d['reason']}")
        if e.get("summary"):
            st.markdown(f"*{e['summary']}*")

        _contacts_section(job, e, key=f"hist_contacts_{job['id']}")

        if e.get("cover_letter"):
            st.divider()
            st.text_area("✉️ Cover letter", e["cover_letter"], height=280,
                         key=f"hist_letter_{job['id']}")
            if e.get("resume_tweaks"):
                st.markdown("**Resume tweaks**")
                st.markdown(e["resume_tweaks"])
            if e.get("review_notes"):
                st.markdown("**🔍 Reviewer notes**")
                st.caption(e["review_notes"])
            kw = e.get("keyword_coverage")
            if kw and (kw["covered"] or kw["missing"]):
                total = len(kw["covered"]) + len(kw["missing"])
                st.markdown(f"**🔑 Keyword coverage: "
                           f"{len(kw['covered'])}/{total}**")
                st.caption(f"✅ {', '.join(kw['covered']) or '—'}")
                st.caption(f"⚠️ {', '.join(kw['missing']) or '—'}")
            _cv_download_button(job, e, key=f"hist_cv_{job['id']}")

        st.divider()
        c1, c2, c3 = st.columns(3)
        if c1.button("✅ Approve", key=f"hist_approve_{job['id']}",
                     type="primary", disabled=decision == "approved"):
            _history_decide(job, "approved")
        if c2.button("❌ Reject", key=f"hist_reject_{job['id']}",
                     disabled=decision == "rejected"):
            _history_decide(job, "rejected")
        if c3.button("⏭ Skip", key=f"hist_skip_{job['id']}",
                     disabled=decision == "skipped"):
            _history_decide(job, "skipped")


def page_history() -> None:
    st.header("📚 History")
    entries = records.all()
    if not entries:
        st.info("No records yet — run JobScout first.")
        return

    render_skill_gaps(entries)
    st.divider()

    df = pd.DataFrame([{
        "updated": e.get("updated", ""),
        "score": e.get("score"),
        "title": e["job"]["title"],
        "company": e["job"]["company"],
        "archetype": e["job"].get("archetype") or "Unclassified",
        "legitimacy": (e["job"].get("legitimacy") or {}).get(
            "tier", "high_confidence"),
        "location": e["job"].get("location", ""),
        "source": e["job"].get("source", ""),
        "publisher": e["job"].get("publisher") or "",
        "decision": e.get("decision") or "undecided",
        "date_applied": (e.get("decided_at") or "")[:10],
        "url": e["job"]["url"],
    } for e in entries])
    st.dataframe(
        df, width="stretch", hide_index=True,
        column_config={
            "url": st.column_config.LinkColumn("posting", display_text="open ↗"),
            "score": st.column_config.NumberColumn(format="%.0f"),
            "date_applied": st.column_config.TextColumn("date applied"),
            "publisher": st.column_config.TextColumn(
                "publisher", help="Origin board for aggregator sources "
                "(e.g. Glassdoor via jsearch)"),
            "archetype": st.column_config.TextColumn(
                "archetype", help="Deterministic role-category tag from "
                "your profile.yaml `archetypes` (or the built-in default)"),
            "legitimacy": st.column_config.TextColumn(
                "legitimacy", help="Block G ghost-job/scam heuristic — "
                "high_confidence / caution / suspicious. A heuristic, "
                "not certainty."),
        })

    archetypes_present = sorted(
        {e["job"].get("archetype") or "Unclassified" for e in entries})
    pick = st.selectbox("🏷️ Filter by archetype",
                        ["All"] + archetypes_present)
    if pick != "All":
        entries = [e for e in entries
                  if (e["job"].get("archetype") or "Unclassified") == pick]

    st.subheader("🔍 Job details")
    st.caption("Grouped by decision. Undecided is where a job lands if "
              "you never clicked Approve/Reject/Skip on the Run page (or "
              "it came from an unattended `--auto` run) — decide on it "
              "here any time. Every tab's buttons work the same, so you "
              "can change your mind later too.")

    with st.container(horizontal=True):
        sort_by = st.multiselect(
            "Sort by", list(SORT_FIELDS), default=["Match rating"],
            key="hist_sort",
            help="Pick more than one to sort like SQL's ORDER BY: the "
                 "first field decides, the next one breaks its ties.")
        order = st.selectbox("Order", ["Descending", "Ascending"],
                             key="hist_order")
    if sort_by:
        entries = sorted(
            entries, key=lambda e: tuple(SORT_FIELDS[f](e) for f in sort_by),
            reverse=order == "Descending")

    buckets: dict[str, list[dict]] = {key: [] for key, _ in DECISION_CATEGORIES}
    for e in entries:
        buckets[e.get("decision") or "undecided"].append(e)

    labels = [f"{label} ({len(buckets[key])})"
              for key, label in DECISION_CATEGORIES]
    # Tab labels carry live counts, so the archetype filter rewrites them —
    # remap the stored selection onto the new label instead of letting an
    # unmatched value silently bounce the user back to the first tab.
    stored = st.session_state.get("hist_tabs")
    if stored and stored not in labels:
        stem = stored.rsplit(" (", 1)[0]
        st.session_state["hist_tabs"] = next(
            (l for l in labels if l.startswith(stem)), labels[0])
    # Sidebar "Show approved jobs →" lands here: preselect its tab by
    # writing the tab widget's state BEFORE st.tabs() instantiates it, and
    # pop the flag so a later manual tab switch isn't overridden.
    focus = st.session_state.pop("history_focus", None)
    keys = [key for key, _ in DECISION_CATEGORIES]
    if focus in keys:
        st.session_state["hist_tabs"] = labels[keys.index(focus)]
    tabs = st.tabs(labels, key="hist_tabs")
    for tab, (key, _) in zip(tabs, DECISION_CATEGORIES):
        with tab:
            if not buckets[key]:
                st.caption("Nothing here.")
            for e in buckets[key]:
                render_history_entry(e)

    c1, c2, c3 = st.columns(3)
    c1.download_button(
        "⬇️ Export all records (JSON)",
        data=json.dumps(records.all(), indent=2, default=str),
        file_name="jobscout_records.json", mime="application/json")
    if notion_sync.available():
        if c2.button("📤 Sync history to Notion",
                     help="Mirrors job metadata, scores, and decisions "
                          "into your own Notion database (set NOTION_API_KEY "
                          "and NOTION_DATABASE_ID). Cover letters and your "
                          "personal details never leave this machine. "
                          "Re-syncing updates existing pages, no duplicates."):
            with st.spinner("Syncing records to Notion…"):
                result = notion_sync.sync_records(records)
            if result is None:
                st.error("Couldn't read your Notion database — check the "
                         "key, the database id, and that the database is "
                         "shared with your integration (••• → Connections).")
            else:
                created, updated, failed = result
                msg = f"Notion: {created} created, {updated} updated"
                if failed:
                    st.warning(f"{msg}, {failed} failed.")
                else:
                    st.success(f"{msg}.")
        if c3.button("🔁 Pull decisions from Notion",
                     help="If you changed a job's Decision cell directly in "
                          "Notion (e.g. from your phone), this reads that "
                          "back and applies it here. Notion has no way to "
                          "push that change to JobScout automatically — "
                          "it requires a public server JobScout doesn't "
                          "run — so pulling on demand is the way to pick "
                          "up decisions made there."):
            with st.spinner("Checking Notion for decisions…"):
                pulled = notion_sync.pull_decisions(records, memory)
            if pulled is None:
                st.error("Couldn't read your Notion database — check the "
                         "key, the database id, and that it's shared with "
                         "your integration.")
            else:
                applied, checked = pulled
                if applied:
                    st.success(f"Applied {applied} decision(s) made in "
                              f"Notion (checked {checked} synced record(s)).")
                    st.rerun()
                else:
                    st.info(f"No new decisions found ({checked} synced "
                           "record(s) checked).")


# ---------------------------------------------------------------------------

if page == "👤 Profile":
    page_profile()
elif page == "🚀 Run JobScout":
    page_run()
else:
    page_history()
