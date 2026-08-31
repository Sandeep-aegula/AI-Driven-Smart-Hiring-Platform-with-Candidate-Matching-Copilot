import datetime
import streamlit as st
import pandas as pd

from frontend.components import api_client
from frontend.services.cache import get_candidates_cached, get_jobs_cached, get_candidate_cached
from backend.schemas.entities import AI_INTERVIEW_ROUND, default_duration_for_round

def _init_state():
    if "interview_view" not in st.session_state:
        st.session_state["interview_view"] = "List"
    if "selected_interview_id" not in st.session_state:
        st.session_state["selected_interview_id"] = None
    if "schedule_candidate_id" not in st.session_state:
        st.session_state["schedule_candidate_id"] = None

def _navigate_to(view, iv_id=None):
    st.session_state["interview_view"] = view
    if iv_id is not None:
        st.session_state["selected_interview_id"] = iv_id
    st.rerun()

def _render_list_view():
    st.markdown("<h3 style='margin-bottom:0;'>📋 Upcoming & Past Interviews</h3>", unsafe_allow_html=True)
    st.markdown("<p style='color:#64748B;'>Manage your interview schedule.</p>", unsafe_allow_html=True)
    
    col1, col2, col3, col4 = st.columns(4)
    with col1:
        status_filter = st.selectbox("Status", ["All", "Unscheduled", "Scheduled", "Feedback Logged", "Completed", "Cancelled"])
    with col2:
        round_filter = st.selectbox("Round", ["All", "HR Screen", "Technical", "Coding", "Behavioral", "System Design", "Managerial", "AI Interview"])
    with col3:
        st.write("")
        st.write("")
        if st.button("🔄 Refresh"):
            api_client.clear_interviews_cache()
            st.rerun()
    with col4:
        st.write("")
        st.write("")
        if st.button("➕ Schedule New", type="primary", width="stretch"):
            st.session_state["schedule_candidate_id"] = None
            _navigate_to("Schedule")
            
    # Need to get jobs and candidates to map IDs to Names
    cands = get_candidates_cached()
    cand_map = {c.get("id"): c for c in cands if isinstance(c, dict)}
    jobs = get_jobs_cached()
    job_map = {j["id"]: j["title"] for j in jobs}

    interviews = api_client.get_interviews(status=status_filter, round_name=round_filter)

    if not interviews:
        st.info("No interviews found for the given filters.")
        return

    # Render table
    data = []
    for iv in interviews:
        job_id = iv.get("job_id")
        cand = cand_map.get(iv.get("candidate_id"))
        # A candidate can only be scheduled for an interview by way of a real
        # application, and every application is tied to a real job -- so the
        # job always resolves. Fall back to the candidate's own job_title
        # (from their application) if the interview's own job_id doesn't
        # resolve, instead of showing an "Unknown" job.
        job_title = job_map.get(job_id) or (cand.get("job_title") if cand else None) or ""
        data.append({
            "ID": iv["id"],
            "Candidate": cand.get("name", "Unknown") if cand else f"Unknown ({iv.get('candidate_id', 'N/A')})",
            "Job": job_title,
            "Round": iv.get("round", ""),
            "Date": iv.get("date", ""),
            "Time": iv.get("time", ""),
            "Status": iv.get("status", "")
        })
        
    df = pd.DataFrame(data)
    
    event = st.dataframe(
        df,
        width="stretch",
        hide_index=True,
        selection_mode="single-row",
        on_select="rerun"
    )
    
    sel_rows = event.selection.rows
    if sel_rows:
        row_idx = sel_rows[0]
        iv_id = df.iloc[row_idx]["ID"]
        if st.button(f"View Interview #{iv_id} Details", type="primary"):
            _navigate_to("Detail", iv_id)


def _render_schedule_view():
    st.markdown("<h3 style='margin-bottom:0;'>➕ Schedule New Interview</h3>", unsafe_allow_html=True)
    if st.button("← Back to List"):
        _navigate_to("List")
        
    cands = get_candidates_cached()
    jobs = get_jobs_cached()
    if not cands or not jobs:
        st.warning("Please ensure there are Candidates and Jobs in the system before scheduling.")
        return

    # Keyed by name alone, candidates sharing a name (this data has several)
    # would silently collapse to whichever is last — the dropdown would show
    # one person but resolve to a different one underneath. Select by list
    # index (always unique) instead.
    valid_cands = [c for c in cands if isinstance(c, dict)]

    # Pre-fill logic
    prefill_cid = st.session_state.get("schedule_candidate_id")
    default_c_idx = 0
    if prefill_cid:
        for i, c in enumerate(valid_cands):
            if c.get("id") == prefill_cid:
                default_c_idx = i
                break

    with st.container(border=True):
        col1, col2 = st.columns(2)
        with col1:
            sel_cand_idx = st.selectbox(
                "Candidate *",
                options=list(range(len(valid_cands))),
                index=default_c_idx,
                format_func=lambda i: valid_cands[i].get("name", "Unknown"),
            )
            selected_cand = valid_cands[sel_cand_idx]
            candidate_id = selected_cand.get("id")

            # Only offer jobs this candidate actually applied to — picking
            # from every job in the system was how "no application found"
            # happened in the first place. Pulled from the candidate detail
            # endpoint, which (unlike the list view) returns every
            # application, not just one.
            cand_detail = get_candidate_cached(candidate_id) or {}
            applications = cand_detail.get("applications", []) or []

            if not applications:
                st.warning(f"{selected_cand.get('name', 'This candidate')} hasn't applied to any job yet — nothing to schedule an interview for.")
                link_col1, link_col2 = st.columns([3, 1])
                with link_col1:
                    link_job_idx = st.selectbox(
                        "Link this candidate to a job",
                        options=list(range(len(jobs))),
                        format_func=lambda i: f"{jobs[i]['title']} ({jobs[i].get('department') or 'N/A'})",
                        key="schedule_link_job_select",
                    )
                with link_col2:
                    st.markdown("<div style='height:28px;'></div>", unsafe_allow_html=True)
                    if st.button("Link", key="schedule_link_job_btn", width="stretch"):
                        link_job_id = jobs[link_job_idx]["id"]
                        result = api_client.apply_candidate_to_job(candidate_id, link_job_id)
                        if result and not result.get("error"):
                            get_candidate_cached.clear()
                            st.toast("Candidate linked to job — pick their job below now.", icon="✅")
                            st.rerun()
                        else:
                            reason = result.get("error") if result else "Unknown error"
                            st.error(f"Failed to link candidate to job: {reason}")
                selected_app = None
                selected_job_id = None
            else:
                sel_app_idx = st.selectbox(
                    "Job *",
                    options=list(range(len(applications))),
                    format_func=lambda i: f"{applications[i]['job_title']} ({applications[i].get('job_department') or 'N/A'})",
                )
                selected_app = applications[sel_app_idx]
                selected_job_id = selected_app["job_id"]

            iv_round = st.selectbox("Round *", ["HR Screen", "Technical", "Coding", "Behavioral", "System Design", "Managerial", "AI Interview"])
            iv_type = st.selectbox("Type", ["Online", "Offline"])
            platform = st.selectbox("Meeting Platform", ["Google Meet", "Zoom", "Microsoft Teams", "In-person"])
        with col2:
            date = st.date_input("Date *", min_value=datetime.date.today())
            time = st.time_input("Time *", value=datetime.time(10, 0))
            # An AI Interview is a short automated voice screen, not an
            # hour-long panel slot -- default it to minutes and step by 1 so
            # the 15-minute step can't drag it back up to an hour.
            _is_ai_round = iv_round == AI_INTERVIEW_ROUND
            duration = st.number_input(
                "Duration (mins) *",
                min_value=1,
                value=default_duration_for_round(iv_round),
                step=1 if _is_ai_round else 15,
            )
            timezone = st.selectbox("Timezone", ["UTC", "America/New_York", "America/Los_Angeles", "Europe/London", "Asia/Kolkata"])
            
        link = st.text_input("Meeting Link (if Online)")
        location = st.text_input("Location (if In-person)")
        recruiter = st.text_input("Interviewer Name(s) (comma separated)")
        instructions = st.text_area("Instructions for Candidate")
        
        if st.button("Schedule Interview", type="primary", disabled=selected_app is None):
            # application_id/job_id came straight from this candidate's own
            # applications list above, so there's nothing left to resolve or
            # mismatch here.
            payload = {
                "application_id": selected_app["id"],
                "candidate_id": candidate_id,
                "job_id": selected_job_id,
                "date": date.isoformat(),
                "time": time.strftime("%H:%M"),
                "duration": duration,
                "round": iv_round,
                "type": iv_type,
                "meeting_platform": platform,
                "meeting_link": link,
                "location": location,
                "panel_members": [x.strip() for x in recruiter.split(",") if x.strip()],
                "recruiter_name": recruiter,
                "instructions": instructions,
                "timezone": timezone,
            }
            res = api_client.schedule_interview(payload)
            if res:
                st.toast("Interview scheduled!", icon="✅")
                _navigate_to("List")


def _render_detail_view():
    iv_id = st.session_state.get("selected_interview_id")
    if not iv_id:
        st.warning("No interview selected.")
        _navigate_to("List")
        return
        
    iv = api_client.get_interview(iv_id)
    if not iv:
        st.error("Interview not found.")
        _navigate_to("List")
        return

    cands = get_candidates_cached()
    cand = next((c for c in cands if isinstance(c, dict) and c.get("id") == iv.get("candidate_id")), None)
    jobs = get_jobs_cached()
    job = next((j for j in jobs if isinstance(j, dict) and j.get("id") == iv.get("job_id")), None)

    cand_name = cand.get("name", "Unknown") if cand else f"Candidate {iv.get('candidate_id', 'N/A')}"
    job_title = job["title"] if job else f"Job {iv.get('job_id', 'N/A')}"

    st.markdown(f"<h3>{cand_name} - {iv.get('round')} Interview</h3>", unsafe_allow_html=True)
    if st.button("← Back to List"):
        _navigate_to("List")
        
    t1, t2, t3 = st.tabs(["Schedule Info", "AI Questions", "Feedback & Decision"])
    
    with t1:
        st.markdown(f"**Job**: {job_title}")
        # A round created by a "Next Round" decision arrives here with no date
        # or time -- this tab is where it gets scheduled, so it has to be an
        # editable form rather than a read-only summary. Going back to
        # "Schedule New" for it is what produced duplicate rows.
        unscheduled = not (iv.get("date") and iv.get("time"))
        if unscheduled:
            st.warning("This round has no date or time yet. Fill in the details below to schedule it.")

        with st.form(f"schedule_info_{iv_id}"):
            round_options = ["HR Screen", "Technical", "Coding", "Behavioral", "System Design", "Managerial", "AI Interview"]
            stored_round = iv.get("round") or ""
            # An auto-created round is named "Round 2" etc., which is not one of
            # the offered names -- append it so the current value stays visible
            # and is not silently rewritten on save.
            if stored_round and stored_round not in round_options:
                round_options = [stored_round] + round_options

            c1, c2 = st.columns(2)
            with c1:
                new_round = st.selectbox("Round *", round_options, index=round_options.index(stored_round) if stored_round in round_options else 0)
                type_options = ["Online", "Offline"]
                new_type = st.selectbox("Type", type_options, index=type_options.index(iv.get("type")) if iv.get("type") in type_options else 0)
                platform_options = ["Google Meet", "Zoom", "Microsoft Teams", "In-person"]
                new_platform = st.selectbox("Meeting Platform", platform_options, index=platform_options.index(iv.get("meeting_platform")) if iv.get("meeting_platform") in platform_options else 0)
                # Inside st.form, so new_round only updates on submit -- key
                # the default off the round as it is stored today.
                _stored_is_ai = stored_round == AI_INTERVIEW_ROUND
                new_duration = st.number_input(
                    "Duration (mins) *",
                    min_value=1,
                    value=int(iv.get("duration") or default_duration_for_round(stored_round)),
                    step=1 if _stored_is_ai else 15,
                )
            with c2:
                try:
                    default_date = datetime.date.fromisoformat(iv.get("date") or "")
                except ValueError:
                    default_date = datetime.date.today() + datetime.timedelta(days=1)
                new_date = st.date_input("Date *", value=default_date)
                default_time = datetime.time(10, 0)
                for fmt in ("%H:%M:%S", "%H:%M"):
                    try:
                        default_time = datetime.datetime.strptime(iv.get("time") or "", fmt).time()
                        break
                    except ValueError:
                        continue
                new_time = st.time_input("Time *", value=default_time)
                tz_options = ["UTC", "America/New_York", "America/Los_Angeles", "Europe/London", "Asia/Kolkata"]
                new_tz = st.selectbox("Timezone", tz_options, index=tz_options.index(iv.get("timezone")) if iv.get("timezone") in tz_options else 0)

            new_link = st.text_input("Meeting Link (if Online)", value=iv.get("meeting_link") or "")
            new_location = st.text_input("Location (if In-person)", value=iv.get("location") or "")
            new_recruiter = st.text_input("Interviewer Name(s) (comma separated)", value=iv.get("recruiter_name") or "")
            new_instructions = st.text_area("Instructions for Candidate", value=iv.get("instructions") or "")

            if st.form_submit_button("Schedule This Round" if unscheduled else "Save Changes", type="primary"):
                payload = {
                    "date": new_date.isoformat(),
                    "time": new_time.strftime("%H:%M"),
                    "duration": int(new_duration),
                    "round": new_round,
                    "type": new_type,
                    "meeting_platform": new_platform,
                    "meeting_link": new_link,
                    "location": new_location,
                    "panel_members": [x.strip() for x in new_recruiter.split(",") if x.strip()],
                    "recruiter_name": new_recruiter,
                    "instructions": new_instructions,
                    "timezone": new_tz,
                    "status": "Scheduled",
                }
                if api_client.update_interview(iv_id, payload):
                    st.toast("Round scheduled." if unscheduled else "Interview updated.", icon="✅")
                    api_client.clear_interviews_cache()
                    st.rerun()
                else:
                    st.error("Failed to save the interview schedule.")

        st.caption(f"Status: {iv.get('status')}")
        
    with t2:
        st.markdown("Generate targeted interview questions based on the candidate's resume and job requirements.")
        c1, c2, c3 = st.columns(3)
        round_options = ["HR", "Technical", "Coding", "Behavioral", "Managerial"]
        stored_round = iv.get("round") if iv.get("round") in round_options else "Technical"
        with c1: round_type = st.selectbox("Round type", round_options, index=round_options.index(stored_round))
        with c2: diff = st.selectbox("Difficulty", ["Easy", "Medium", "Hard"], index=1)
        with c3: num_q = st.number_input("Number of Questions", min_value=1, max_value=15, value=3)

        question_cache_key = f"{round_type.lower()}|{diff.lower()}|{int(num_q)}"
        
        # if st.button("Generate Questions", type="primary"):
        #     with st.spinner("AI is generating questions..."):
        #         response = api_client.generate_interview_questions(iv_id, round_type, diff, int(num_q))
        #         if response and response.get("questions"):
        #             st.success("Questions Generated!")
        #             api_client.clear_interviews_cache()
        #             st.rerun()
        #         elif response and response.get("error"):
        #             st.error(f"Failed to generate questions: {response['error']}")
        #         else:
        #             st.error("Failed to generate questions. Please try again.")
        if st.button("Generate Questions", type="primary"):
            with st.spinner("AI is generating questions..."):
                response = api_client.generate_interview_questions(iv_id, round_type, diff, int(num_q))
                if response and response.get("questions"):
                    # Keyed by the configuration it was generated for. Keyed by
                    # interview alone, changing the round or the count still
                    # showed the previous set, so the count looked ignored.
                    st.session_state[f"iv_questions_{iv_id}|{question_cache_key}"] = response["questions"]
                    st.success("Questions Generated!")
                    api_client.clear_interviews_cache()
                elif response and response.get("error"):
                    st.error(f"Failed to generate questions: {response['error']}")
                else:
                    st.error("Failed to generate questions. Please try again.")

        qs_cached = (st.session_state.get(f"iv_questions_{iv_id}|{question_cache_key}")
                     or iv.get("generated_question_sets", {}).get(question_cache_key, []))
        if qs_cached:
            st.markdown("### Generated Questions")
            for i, q in enumerate(qs_cached):
                with st.expander(f"Q{i+1}: {q.get('question', '')}"):
                    st.markdown("**Model Answer:**")
                    st.write(q.get("model_answer", ""))
                    st.markdown("**Evaluation Guideline:**")
                    st.write(q.get("evaluation_guideline", ""))        
                    
        # qs_cached = iv.get("generated_question_sets", {}).get(question_cache_key, [])
        # if qs_cached:
        #     st.markdown("### Generated Questions")
        #     for i, q in enumerate(qs_cached):
        #         with st.expander(f"Q{i+1}: {q.get('question', '')}"):
        #             st.markdown("**Model Answer:**")
        #             st.write(q.get("model_answer", ""))
        #             st.markdown("**Evaluation Guideline:**")
        #             st.write(q.get("evaluation_guideline", ""))

    with t3:
        fb = iv.get("feedback", {})
        with st.form("feedback_form"):
            st.markdown("#### Log Feedback")
            c1, c2 = st.columns(2)
            with c1:
                t = st.slider("Technical", 0, 10, int(fb.get("technical_evaluation", 0)))
                c = st.slider("Communication", 0, 10, int(fb.get("communication_rating", 0)))
                cd = st.slider("Coding", 0, 10, int(fb.get("coding_assessment", 0)))
            with c2:
                p = st.slider("Problem Solving", 0, 10, int(fb.get("problem_solving", 0)))
                b = st.slider("Behavioral", 0, 10, int(fb.get("behavioral_assessment", 0)))
                
            notes = st.text_area("Interview Notes", fb.get("interview_notes", ""))
            
            if st.form_submit_button("Save Feedback"):
                payload = {
                    "technical_evaluation": t, "communication_rating": c, 
                    "coding_assessment": cd, "problem_solving": p, "behavioral_assessment": b,
                    "interview_notes": notes
                }
                res = api_client.add_interview_feedback(iv_id, payload)
                if res:
                    st.toast("Feedback saved!")
                    api_client.clear_interviews_cache()
                    st.rerun()

        st.markdown("---")
        st.markdown("#### Final Decision")
        cur_dec = iv.get("decision", "")
        dec_opts = ["", "Selected", "Rejected", "Hold", "Next Round"]
        idx = dec_opts.index(cur_dec) if cur_dec in dec_opts else 0
        new_dec = st.selectbox("Decision", dec_opts, index=idx)
        button_label = "Select Candidate" if new_dec == "Selected" else "Log Decision"
        button_disabled = not bool(new_dec)
        
        if button_disabled:
            st.caption("Please select a decision to enable this button.")
            
        if st.button(button_label, disabled=button_disabled):
            res = api_client.log_interview_decision(iv_id, new_dec)
            if res and res.get("success"):
                data = res.get("data", {})
                if data.get("onboarding_id"):
                    st.success(f"Candidate selected and moved to Onboarding!")
                elif data.get("next_interview_id"):
                    st.success(f"Candidate selected and moved to the next interview round.")
                else:
                    st.success(f"Decision '{new_dec}' logged successfully.")
                api_client.clear_interviews_cache()
                st.rerun()
            else:
                error_msg = res.get("error", "Failed to log decision.") if res else "Failed to log decision."
                st.error(f"Failed to log decision: {error_msg}")

    # with t4:
    #     st.markdown("Draft an email to the candidate regarding this interview.")
    #     mode = "Result" if iv.get("decision") else "Invitation"
    #     mode_sel = st.selectbox("Email Mode", ["Invitation", "Result"], index=0 if mode == "Invitation" else 1)
        
    #     draft_key = f"iv_draft_{iv_id}_{mode_sel}"
    #     if st.button(f"Generate {mode_sel} Draft"):
    #         with st.spinner("Drafting email..."):
    #             draft = api_client.draft_interview_email(iv_id, mode_sel)
    #             if draft:
    #                 st.session_state[draft_key] = draft
    #             else:
    #                 st.error("Failed to generate draft.")
                    
    #     draft_data = st.session_state.get(draft_key)
    #     if draft_data:
    #         subj = st.text_input("Subject", value=draft_data.get("subject", ""))
    #         body = st.text_area("Body", value=draft_data.get("body", ""), height=250)
    #         if st.button("Send Email", type="primary"):
    #             with st.spinner("Sending..."):
    #                 res = api_client.send_interview_email(iv_id, subj, body)
    #                 if res:
    #                     st.success("Email sent! (Saved to candidate history)")
    #                     del st.session_state[draft_key]
    #                 else:
    #                     st.error("Failed to send email.")
                        
    #     st.markdown("#### Email History")
    #     history = api_client.get_interview_email_history(iv_id)
    #     if not history:
    #         st.info("No emails sent yet.")
    #     else:
    #         for h in history:
    #             with st.expander(f"{h.get('sent_at')} - {h.get('subject')}"):
    #                 st.text(h.get("body"))


def render_interview_management():
    _init_state()
    
    st.markdown("""
    <h1 style="font-size:1.6rem;font-weight:800;color:#0F172A;margin:0 0 4px 0;">
        📅 Interview Management
    </h1>
    <hr style="margin:0 0 20px 0;border:none;border-top:1px solid #F1F5F9;">
    """, unsafe_allow_html=True)
    
    view = st.session_state["interview_view"]
    if view == "List":
        _render_list_view()
    elif view == "Schedule":
        _render_schedule_view()
    elif view == "Detail":
        _render_detail_view()
