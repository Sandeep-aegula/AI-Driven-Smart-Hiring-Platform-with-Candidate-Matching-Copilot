import logging

import pandas as pd
import streamlit as st
from frontend.components import api_client
from frontend.services.cache import get_jobs_cached
from frontend.utils.constants import SHORTLISTABLE_CANDIDATE_STATUSES


logger = logging.getLogger(__name__)


PLACEHOLDER_EMAIL_DOMAINS = ("example.com", "example.org", "example.net", "test.com")
NOT_SPECIFIED = "Not specified"


def _shown(value, fallback: str = NOT_SPECIFIED) -> str:
    """Field text for display: never render an empty cell."""
    text = str(value).strip() if value is not None else ""
    return text or fallback


def _is_real_candidate_email(email: str) -> bool:
    """Seed/test rows use placeholder domains -- keep them out of the recruiter view."""
    return bool(email) and not email.strip().lower().endswith(PLACEHOLDER_EMAIL_DOMAINS)


def _experience_label(years) -> str:
    try:
        years = int(years or 0)
    except (TypeError, ValueError):
        years = 0
    return "Fresher" if years == 0 else f"{years} Yrs"


def render_candidates():
    st.markdown(
        """
        <h1 style="font-size:1.6rem;font-weight:800;color:#0F172A;margin:0 0 4px 0;">
          👥 Candidate Management
        </h1>
        <p style="font-size:0.85rem;color:#64748B;margin:0 0 20px 0;font-weight:500;">
          Review, compare, and email candidates using AI.
        </p>
        """,
        unsafe_allow_html=True,
    )

    # Init state
    if "selected_candidate_id" not in st.session_state:
        st.session_state.selected_candidate_id = None
    if "compare_mode" not in st.session_state:
        st.session_state.compare_mode = False

    # Route logic
    if st.session_state.compare_mode:
        _render_compare_view()
    elif st.session_state.selected_candidate_id:
        _render_candidate_profile(st.session_state.selected_candidate_id)
    else:
        _render_candidates_list()


def _render_candidates_list():
    jobs = get_jobs_cached()
    job_opts = {j["id"]: j["title"] for j in jobs}
    job_opts[0] = "All Jobs"

    # Filters
    cf1, cf2, cf3 = st.columns([2, 1.5, 2])
    with cf1:
        job_filter = st.selectbox(
            "Job Filter",
            options=list(job_opts.keys()),
            format_func=lambda x: job_opts[x],
            index=list(job_opts.keys()).index(0),
        )
    with cf2:
        status_filter = st.selectbox(
            "Status",
            ["All", "Applied", "Under Review", "Shortlisted", "Interview Scheduled", "Interviewed", "Hired", "Rejected"],
        )
    with cf3:
        min_score = st.slider("Minimum Match Score", 0, 100, 0)

    job_id_param = None if job_filter == 0 else job_filter
    try:
        candidates = api_client.get_candidates(
            status=status_filter,
            job_id=job_id_param,
            min_match_score=min_score,
            raise_on_error=True,
        )
    except Exception as exc:
        st.error(f"Failed to load candidates: {exc}")
        return

    logger.info("Candidates tab received %s candidate rows", len(candidates))

    if not candidates:
        st.info("No candidates found.")
        return

    valid_candidates = [candidate for candidate in candidates if isinstance(candidate, dict)]
    if len(valid_candidates) != len(candidates):
        logger.warning("Candidates tab received %s invalid row(s)", len(candidates) - len(valid_candidates))
        st.warning("Some candidate records were ignored because the API returned invalid data.")

    candidates = [c for c in valid_candidates if _is_real_candidate_email(c.get("email", ""))]
    hidden = len(valid_candidates) - len(candidates)
    if hidden:
        logger.info("Candidates tab hid %s placeholder-domain row(s)", hidden)

    if not candidates:
        st.info("No candidates found.")
        return

    df_data = []
    for c in candidates:
        apps = c.get("applications", [])
        matching_app = next( (a for a in apps if a.get("id") == c.get("application_id")), {} )
        # The backend already resolves this across the application score, the
        # application and the candidate row (see _resolve_match_score), so take
        # it as given. A 0 here means there was genuinely nothing to score --
        # no application and no skills on file -- so show a dash rather than
        # implying the candidate scored zero.
        score = c.get("match_score") or 0
        df_data.append(
            {
                "App ID": c.get("application_id", ""),
                "ID": c.get("id", ""),
                "JobID": c.get("job_id"),
                "Email": c.get("email", ""),
                "Job": _shown(c.get("job_title"), "Not assigned"),
                "Match": f"{score}%" if score else "—",
                "Name": _shown(c.get("name"), "Unknown"),
                "Status": _shown(matching_app.get("status") or c.get("status"), "Unknown"),
                "Experience": _experience_label(c.get("years_experience")),
                "Rec": _shown(c.get("hire_recommendation"), "Not rated"),
                "Updated": c.get("updated_at", "")[:10] if c.get("updated_at") else "",
            }
        )
    df = pd.DataFrame(df_data)
    # Ensure App ID is the first column for shortlist; keep ID as secondary reference.
    # JobID rides along (hidden) so "Compare Selected" can tell whether the
    # selected rows share a job without requiring the Job Filter to be preset.
    df = df[["App ID", "ID", "JobID", "Email", "Job", "Match", "Name", "Status", "Experience", "Rec", "Updated"]]

    event = st.dataframe(
        df,
        width="stretch",
        hide_index=True,
        on_select="rerun",
        selection_mode="multi-row",
        column_config={
            "App ID": st.column_config.NumberColumn(width="small"),
            "ID": st.column_config.NumberColumn(width="small"),
            "JobID": None,
            "Email": st.column_config.TextColumn(width="medium"),
            "Job": st.column_config.TextColumn(width="medium"),
            "Match": st.column_config.TextColumn(width="small"),
            "Status": st.column_config.TextColumn(width="small"),
        },
    )
    selected_rows = event.selection.rows if hasattr(event, "selection") else []

    c1, c2, c3, c4 = st.columns([2, 2, 2, 2])
    with c1:
        if st.button(
            "View Profile",
            type="primary",
            disabled=len(selected_rows) != 1,
            width="stretch",
        ):
            st.session_state.selected_candidate_id = int(df.iloc[selected_rows[0]]["ID"])
            st.rerun()
    with c2:
        if st.button(
            "Compare Selected",
            disabled=len(selected_rows) < 2 or len(selected_rows) > 4,
            width="stretch",
        ):
            # Compare against a job every selected candidate actually applied
            # to. The JobID column only carries each row's primary
            # application, so two candidates who share a job still look
            # mismatched there whenever their primary applications differ --
            # and two distinct jobs can carry the same title, which made the
            # old check reject selections that looked identical on screen.
            # Intersect their full application lists instead.
            applied_jobs = []
            for row_idx in selected_rows:
                cand_id = int(df.iloc[row_idx]["ID"])
                job_ids = set()
                primary_job = df.iloc[row_idx]["JobID"]
                if pd.notna(primary_job):
                    job_ids.add(int(primary_job))
                detail = api_client.get_candidate(cand_id) or {}
                for app in detail.get("applications") or []:
                    if app.get("job_id"):
                        job_ids.add(int(app["job_id"]))
                applied_jobs.append((df.iloc[row_idx]["Name"], job_ids))

            shared_jobs = set.intersection(*[jobs for _, jobs in applied_jobs])

            def _job_label(job_id: int) -> str:
                return f"{job_opts.get(job_id, 'Unknown job')} (#{job_id})"

            if not any(jobs for _, jobs in applied_jobs):
                st.error("Selected candidates aren't linked to any job, so they can't be compared.")
            elif not shared_jobs:
                detail_lines = "; ".join(
                    f"{name}: {', '.join(_job_label(j) for j in sorted(jobs)) or 'no application'}"
                    for name, jobs in applied_jobs
                )
                st.error(
                    "Selected candidates have no job in common, so there is nothing to "
                    f"compare them on. Applications on file — {detail_lines}."
                )
            else:
                # Honour the Job Filter when it names one of the shared jobs,
                # otherwise prefer the first selection's own job.
                primary_job = df.iloc[selected_rows[0]]["JobID"]
                if job_id_param in shared_jobs:
                    chosen_job = job_id_param
                elif pd.notna(primary_job) and int(primary_job) in shared_jobs:
                    chosen_job = int(primary_job)
                else:
                    chosen_job = sorted(shared_jobs)[0]
                st.session_state.compare_cands = [int(df.iloc[r]["ID"]) for r in selected_rows]
                st.session_state.compare_job_id = chosen_job
                st.session_state.compare_job_label = _job_label(chosen_job)
                st.session_state.compare_mode = True
                st.rerun()
    with c3:
        shortlist_disabled = len(selected_rows) == 0
        # Check if any selected candidates are in non-shortlistable status
        non_shortlistable_selected = False
        # Candidates without an application record have no App ID (NaN in the
        # dataframe) and can't be shortlisted — there's nothing to shortlist.
        missing_app_id_selected = False
        if selected_rows:
            for r in selected_rows:
                candidate_status = df.iloc[r]["Status"].strip().lower()
                # st.caption(f"DEBUG status = '{candidate_status}' (len={len(candidate_status)})")
                if candidate_status not in SHORTLISTABLE_CANDIDATE_STATUSES:
                    non_shortlistable_selected = True
                if pd.isna(df.iloc[r]["App ID"]):
                    missing_app_id_selected = True
        if non_shortlistable_selected or missing_app_id_selected:
            shortlist_disabled = True
        shortlist_label = (
            f"Shortlist Selected ({len(selected_rows)})" if selected_rows else "Shortlist Selected"
        )
        if missing_app_id_selected:
            shortlist_help = "One or more selected candidates have no application on file and can't be shortlisted."
        elif non_shortlistable_selected:
            shortlist_help = "Cannot shortlist candidates that are already Hired, Rejected, Shortlisted, or Interviewed"
        else:
            shortlist_help = None
        if st.button(
            shortlist_label,
            disabled=shortlist_disabled,
            width="stretch",
            help=shortlist_help,
        ):
            selected_app_ids = [int(df.iloc[r]["App ID"]) for r in selected_rows if pd.notna(df.iloc[r]["App ID"])]
            with st.spinner(f"Shortlisting {len(selected_app_ids)} candidate(s)..."):
                result = api_client.shortlist_bulk(selected_app_ids)
                if result and result.get("success"):
                    updated = result.get("updated_count", 0)
                    failed = result.get("failed_count", 0)
                    if failed == 0:
                        st.success(f"✅ Shortlisted {updated} candidate(s) successfully.")
                    else:
                        st.warning(
                            f"⚠️ Shortlisted {updated} candidate(s); {failed} failed.")
                        for failure in result.get("failures", []):
                            app_id = failure.get("application_id", "?")
                            error = failure.get("error", "Unknown error")
                            st.error(f"Application {app_id}: {error}")
                    st.rerun()
                else:
                    st.error("Failed to shortlist selected candidates.")
    with c4:
        if st.button("Clear Selection", width="stretch"):
            st.session_state.compare_cands = []
            st.rerun()

    if len(selected_rows) > 4:
        st.warning("Please select a maximum of 4 candidates to compare.")


def _render_compare_view():
    st.button("← Back to List", on_click=lambda: st.session_state.update({"compare_mode": False}))
    st.markdown("### Candidate Comparison")
    job_label = st.session_state.get("compare_job_label")
    if job_label:
        st.caption(f"Compared against {job_label}")

    # Cache the result under a key tied to this exact candidate set + job so
    # it survives navigating to another module and back (or any other
    # rerun) instead of paying for a fresh, slow AI call every single time
    # this view renders. Only an explicit "Regenerate" click discards it.
    cand_key = "-".join(str(c) for c in sorted(st.session_state.compare_cands))
    rkey = f"compare_result_{cand_key}_{st.session_state.compare_job_id}"

    if rkey not in st.session_state:
        with st.spinner("AI is analyzing and comparing candidates..."):
            st.session_state[rkey] = api_client.compare_candidates(
                st.session_state.compare_cands,
                st.session_state.compare_job_id,
            )

    res = st.session_state.get(rkey)
    if not res or res.get("error"):
        st.error(f"Comparison failed: {res.get('error')}" if res and res.get("error") else "Comparison failed.")
        if st.button("Retry"):
            st.session_state.pop(rkey, None)
            st.rerun()
        return

    table = res.get("comparison_table", [])
    if not table:
        st.warning("AI returned no comparison data. Please try again.")
        if st.button("Retry"):
            st.session_state.pop(rkey, None)
            st.rerun()
        return

    if st.button("🔄 Regenerate Comparison"):
        st.session_state.pop(rkey, None)
        st.rerun()

    cols = st.columns(len(table))
    for i, col in enumerate(cols):
        with col:
            st.markdown(f"**{table[i].get('name')}**")
            st.markdown("**Strengths:**\n" + table[i].get("strengths", ""))
            st.markdown("**Weaknesses:**\n" + table[i].get("weaknesses", ""))
            st.info(f"**AI Recommendation:**\n{res.get('recommendation', '')}")


def _render_candidate_profile(candidate_id: int):
    st.button("← Back to List", on_click=lambda: st.session_state.update({"selected_candidate_id": None}))
    candidate = api_client.get_candidate(candidate_id)
    if not candidate:
        st.error("Candidate not found.")
        return

    resume_summary = candidate.get("resume_summary") or candidate.get("summary", "No resume summary available.")
    skills = [s.get("name") if isinstance(s, dict) else str(s) for s in candidate.get("skills", [])]
    experience_items = (
        candidate.get("experience")
        if isinstance(candidate.get("experience"), list)
        else ([candidate.get("experience")] if candidate.get("experience") else [])
    )
    education_items = (
        candidate.get("education")
        if isinstance(candidate.get("education"), list)
        else ([candidate.get("education")] if candidate.get("education") else [])
    )
    projects = (
        candidate.get("projects")
        if isinstance(candidate.get("projects"), list)
        else ([candidate.get("projects")] if candidate.get("projects") else [])
    )
    certifications = (
        candidate.get("certifications")
        if isinstance(candidate.get("certifications"), list)
        else ([candidate.get("certifications")] if candidate.get("certifications") else [])
    )
    skill_breakdown = candidate.get("skill_match_breakdown", {}) or {}

    hire_rec = candidate.get("hire_recommendation") or (
        "Strong Hire"
        if candidate.get("match_score", 0) >= 85
        else "Hire"
        if candidate.get("match_score", 0) >= 70
        else "Hold"
        if candidate.get("match_score", 0) >= 50
        else "Reject"
    )
    status = candidate.get("status") or "Unknown"
    match_score = candidate.get("match_score", 0)
    current_title = candidate.get("current_title", "")
    location = candidate.get("location", "")

    current_company = candidate.get("current_company", "")

    st.markdown(f"## {_shown(candidate.get('name'), 'Unknown candidate')}")
    headline = _shown(current_title, "Role not specified")
    if str(current_company).strip():
        headline += f" at {current_company}"
    st.markdown(f"**{headline}** • {_shown(location)}")

    cards = st.columns([1.25, 1, 1, 1])
    cards[0].metric("Match Score", f"{match_score}%", delta=hire_rec)
    cards[1].metric("Status", status)
    cards[2].metric("Recommendation", hire_rec)
    cards[3].metric("Experience", _experience_label(candidate.get("years_experience")))

    t1, t2, t3, t4, t5 = st.tabs(
        ["Candidate Overview", "AI Ranking", "Skill Gap", "Recruiter Actions", "Email"]
    )

    with t1:
        c1, c2 = st.columns([2, 1])
        with c1:
            st.markdown("#### Candidate Information")
            st.write(f"**Email:** {_shown(candidate.get('email'))}")
            st.write(f"**Phone:** {_shown(candidate.get('phone'))}")
            st.write(f"**LinkedIn:** {_shown(candidate.get('linkedin'), 'Not linked')}")
            st.write(f"**GitHub:** {_shown(candidate.get('github'), 'Not linked')}")
            st.write(f"**Portfolio:** {_shown(candidate.get('portfolio'), 'Not linked')}")
            st.write(f"**Current Title:** {_shown(current_title)}")
            st.write(f"**Current Company:** {_shown(current_company)}")
            st.write(f"**Location:** {_shown(location)}")
            st.write(f"**Experience:** {_experience_label(candidate.get('years_experience'))}")
            st.write(f"**Status:** {_shown(status, 'Unknown')}")
            st.write(f"**Tags:** {', '.join(candidate.get('tags', [])) or NOT_SPECIFIED}")
            st.markdown("#### Resume Overview")
            st.write(_shown(resume_summary, "No resume summary available."))

        with c2:
            st.markdown("#### Resume Matching")
            st.write(f"**Overall Match Score:** {match_score}%")
            st.write(f"**AI Recommendation:** {hire_rec}")
            st.markdown("**Skill Match Breakdown**")
            if skill_breakdown:
                for key, value in skill_breakdown.items():
                    st.write(f"- **{key.replace('_', ' ').title()}:** {value}")
            else:
                st.write("No breakdown available.")

            st.markdown("#### Skills")
            st.write(", ".join(skills) if skills else "No skills available.")

            st.markdown("#### Experience")
            if experience_items:
                for item in experience_items:
                    st.write(f"- {item}")
            else:
                st.write("No experience details available.")

            st.markdown("#### Education")
            if education_items:
                for item in education_items:
                    st.write(f"- {item}")
            else:
                st.write("No education details available.")

            st.markdown("#### Projects")
            if projects:
                for item in projects:
                    st.write(f"- {item}")
            else:
                st.write("No project details available.")

            st.markdown("#### Certifications")
            if certifications:
                for item in certifications:
                    st.write(f"- {item}")
            else:
                st.write("No certifications available.")

    with t2:
        st.markdown("#### Candidate Ranking & AI Suitability")
        rank_res = {}
        # Truthy, not key-existence: the column exists on every row and is empty
        # until the AI has run, so a key check would permanently skip generation
        # and the tab would read "unavailable" forever.
        if candidate.get("ranking_explanation"):
            rank_res = {"ranking_explanation": candidate["ranking_explanation"]}
        else:
            with st.spinner("AI is evaluating candidate rank..."):
                rank_res = api_client.get_candidate_rank(candidate_id)
        if rank_res:
            api_client.clear_candidates_cache()
            st.write(
                rank_res.get("ranking_explanation", "AI ranking is unavailable at this time.")
            )

        st.markdown("#### Recommendation Summary")
        st.write(f"**Final AI Decision:** {hire_rec}")
        st.write(f"**Hiring Confidence:** {match_score}%")
        st.write(f"**Candidate Strengths:** {candidate.get('summary', 'Not available.')}")
        st.write(f"**Candidate Concerns:** {candidate.get('concerns', 'No concerns recorded.')}")

    with t3:
        st.markdown("#### Skill Gap Analysis")
        gap_res = {}
        # Same as the ranking tab: the saved analysis is reused across page
        # navigation, and only a genuinely empty one triggers a new AI run.
        if candidate.get("skill_gap_analysis"):
            gap_res = candidate["skill_gap_analysis"]
        else:
            with st.spinner("AI is analyzing skill gaps..."):
                gap_res = api_client.get_candidate_skill_gap(candidate_id)
        if gap_res and "error" not in gap_res:
            api_client.clear_candidates_cache()
            _render_skill_gap_ui(gap_res)

            st.markdown("#### Skill Match Details")
            st.write(
                f"**Required Skills:** {', '.join(gap_res.get('required_skills', [])) or 'N/A'}"
            )
            st.write(
                f"**Existing Skills:** {', '.join(gap_res.get('matched_skills', [])) or 'N/A'}"
            )
            st.write(
                f"**Missing Skills:** {', '.join(gap_res.get('missing_skills', [])) or 'N/A'}"
            )
            st.write(
                f"**Skill Match Percentage:** {gap_res.get('match_percentage', 0)}%"
            )
            st.write(
                f"**Learning Recommendations:** {gap_res.get('improvement_suggestions', 'No recommendations available.')}"
            )
        else:
            st.error("Failed to generate skill gap analysis.")

    with t4:
        st.markdown("#### Recruiter Actions")
        action_cols = st.columns(4)
        with action_cols[0]:
            if st.button("🌟 Shortlist", width="stretch"):
                api_client.update_candidate_status(candidate_id, "Shortlisted")
                st.success("Candidate shortlisted.")
                st.rerun()
        with action_cols[1]:
            if st.button("📅 Move to Interview", width="stretch"):
                api_client.update_candidate_status(candidate_id, "Interview Scheduled")
                st.session_state["current_page"] = "Interviews"
                st.session_state["interview_view"] = "Schedule"
                st.session_state["schedule_candidate_id"] = candidate_id
                st.rerun()
        with action_cols[2]:
            if st.button("❌ Reject", width="stretch"):
                api_client.update_candidate_status(candidate_id, "Rejected")
                st.error("Candidate rejected.")
                st.rerun()
        with action_cols[3]:
            if st.button("🎉 Hire", width="stretch"):
                api_client.update_candidate_status(candidate_id, "Hired")
                st.toast("Candidate moved to hiring onboarding.", icon="🎉")
                st.rerun()

        st.markdown("---")

        selected_decision = st.selectbox(
            "Final AI Decision",
            ["Strong Hire", "Hire", "Hold", "Reject"],
            index=["Strong Hire", "Hire", "Hold", "Reject"].index(hire_rec)
            if hire_rec in ["Strong Hire", "Hire", "Hold", "Reject"]
            else 2,
        )
        confidence = st.slider("Hiring Confidence", 0, 100, match_score)
        recruiter_note = st.text_area(
            "Recruiter Notes",
            value="",
            placeholder="Add notes for the hiring team...",
        )
        if st.button("Save Decision & Note"):
            api_client.add_candidate_note(
                candidate_id,
                f"Decision: {selected_decision}. Notes: {recruiter_note}",
            )
            st.success("Decision and note saved.")
            st.rerun()

        if candidate.get("notes"):
            st.markdown("#### Past Recruiter Notes")
            for note in candidate.get("notes", []):
                st.info(
                    f"**{note.get('author')}**: {note.get('note')} ({note.get('created_at', '')[:10]})"
                )

    with t5:
        st.markdown("#### AI Email Generator")
        apps = candidate.get("applications", [])
        if not apps:
            st.warning("Candidate must be tied to a job to generate context-aware emails.")
        else:
            job_id = apps[0].get("job_id")
            c1, c2 = st.columns([1, 2])
            with c1:
                email_type = st.selectbox(
                    "Email Type",
                    [
                        "Interview Invitation",
                        "Selection",
                        "Rejection",
                        "Additional Information Request",
                        "Offer Letter",
                    ],
                )
                if st.button("Generate Draft", type="primary", width="stretch"):
                    with st.spinner("AI drafting email..."):
                        res = api_client.generate_candidate_email(
                            candidate_id, email_type, job_id
                        )
                    if res and not res.get("error"):
                        st.session_state[f"email_subj_{candidate_id}"] = res.get(
                            "subject", ""
                        )
                        st.session_state[f"email_body_{candidate_id}"] = res.get(
                            "body", ""
                        )
                    else:
                        reason = res.get("error") if res else "Unknown error"
                        st.error(f"Failed to generate draft: {reason}")

            with c2:
                subj_key = f"email_subj_{candidate_id}"
                body_key = f"email_body_{candidate_id}"
                if subj_key in st.session_state:
                    subj = st.text_input("Subject", value=st.session_state[subj_key])
                    body = st.text_area(
                        "Body",
                        value=st.session_state[body_key],
                        height=220,
                    )
                    if st.button("Send Email", type="primary"):
                        res = api_client.send_candidate_email(candidate_id, subj, body)
                        if res and res.get("success"):
                            st.success("Email sent and saved to history.")
                            st.session_state.pop(subj_key, None)
                            st.session_state.pop(body_key, None)
                            api_client.clear_candidates_cache()
                            st.rerun()
                        elif res:
                            st.error(res.get("message") or res.get("error_message") or "Email service failed to send the message.")

            st.markdown("---")
            st.markdown("#### Email History")
            history = api_client.get_candidate_email_history(candidate_id)
            if not history:
                st.write("No emails sent yet.")
            for msg in history:
                with st.expander(
                    f"{msg.get('sent_at', '')[:10]} - {msg.get('subject') or 'No Subject'} ({msg.get('status') or 'Unknown'})"
                ):
                    st.write(msg.get("body", ""))


def _render_skill_gap_ui(gap: dict):
    st.write(f"**Match Percentage:** {gap.get('match_percentage')}%")
    col1, col2 = st.columns(2)
    with col1:
        st.markdown("✅ **Matched Skills**")
        for s in gap.get("matched_skills", []):
            st.write(f"- {s}")
    with col2:
        st.markdown("❌ **Missing Skills**")
        for s in gap.get("missing_skills", []):
            st.write(f"- {s}")
    st.markdown("**Improvement Suggestions**")
    st.info(gap.get("improvement_suggestions", "None"))
