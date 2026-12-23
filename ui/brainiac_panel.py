"""
"How my schedules run" panel: choose CLUWE (default) or Brainiac cron, and
sync the Brainiac crontab after schedule changes. Shown only to users allowed
to use Brainiac (see BRAINIAC_USERS). The login password is reused from memory
(core.login_vault) and never stored on disk.
"""
import streamlit as st

from core import brainiac_cron as bc
from ui.brainiac_auth import password_input, after_use


def render():
    username = st.session_state.get("auth_user", "").strip()
    user_id = st.session_state.get("user_id")
    if not user_id or not bc.can_use_brainiac(username):
        return

    settings = bc.get_settings(user_id)
    on_brainiac = settings["run_via"] == "brainiac"
    pending = bc.needs_sync(user_id)
    syncing = bc.is_syncing(user_id)

    if bc.brainiac_only():
        _render_brainiac_mode(username, user_id, settings, pending, syncing)
        return

    if on_brainiac and syncing:
        st.info("🔄 Updating your Brainiac crontab... refresh in a few seconds.")
    elif on_brainiac and pending:
        st.warning("⚠️ **Your Brainiac crontab is out of date.** Recent schedule changes are not "
                   "on Brainiac yet. Update it below."
                   + (f"  \nLast attempt: {settings['last_sync_msg']}"
                      if not settings["last_sync_ok"] and settings["last_sync_msg"] else ""))

    label = ("🖥️ Schedules run via **Brainiac cron**" if on_brainiac
             else "☁️ Schedules run via **CLUWE** (this app submits them)")
    with st.expander(label, expanded=on_brainiac and pending and not syncing):
        if on_brainiac:
            st.markdown(
                "Your active schedules are entries in **your own crontab on Brainiac**. They run "
                "even when this app is restarted or you are logged out. Each run emails you its "
                "result. This app only edits its own `RecurringScheduler` block; CLUWE's block "
                "and your other entries are never touched.")
            if settings["last_sync_at"]:
                icon = "✅" if settings["last_sync_ok"] else "❌"
                st.caption(f"{icon} Last sync {settings['last_sync_at']}: {settings['last_sync_msg']}")
            st.caption("The crontab updates automatically when you log in. After adding, editing "
                       "or deactivating schedules, update it here.")
        else:
            st.markdown(
                "**Switch to Brainiac cron** to run your schedules from your own crontab on "
                "Brainiac, the same way CLUWE's job scheduler does. Jobs keep running when "
                "this app restarts or your session expires. You can switch back at any time.")

        with st.form("brainiac_sync_form", clear_on_submit=True):
            password = password_input("bp_sync_pw", f"Brainiac password for {username}")
            c1, c2 = st.columns(2)
            with c1:
                if on_brainiac:
                    do_sync = st.form_submit_button("🔄 Update Brainiac crontab", type="primary")
                else:
                    do_sync = st.form_submit_button("🖥️ Switch to Brainiac cron", type="primary")
            with c2:
                do_back = (st.form_submit_button("☁️ Switch back to CLUWE")
                           if on_brainiac else False)

        if do_sync or do_back:
            if not password:
                st.error("Enter your password.")
                return
            mode = "cluwe" if do_back else "brainiac"
            with st.spinner("Updating your crontab on Brainiac..."):
                result = bc.sync_user(username, password, user_id, mode=mode)
            after_use(password, None if result["ok"] else Exception(result["message"]))
            del password
            if result["ok"]:
                st.success(result["message"]
                           + (f" Imported {result['imported']} run result(s)." if result["imported"] else ""))
            else:
                st.error(f"Brainiac update failed; nothing was switched. {result['message']}")
            for p in result["problems"]:
                st.warning(f"Skipped: {p}")


def _render_brainiac_mode(username, user_id, settings, pending, syncing):
    """All jobs run on Brainiac. The crontab updates automatically after each
    change, so nothing is shown -- except a password prompt when changes could
    not be applied (e.g. the app restarted and the login password is gone)."""
    if syncing or not pending:
        return
    from ui.brainiac_auth import remembered_password
    pw = remembered_password()
    st.warning("⚠️ Some schedule changes are not on Brainiac yet."
               + ("" if pw else " Enter your password to apply them."))
    with st.form("brainiac_mode_form", clear_on_submit=True):
        password = pw or st.text_input(f"Password for {username}", type="password", key="bp_mode_pw")
        go = st.form_submit_button("🔄 Apply changes on Brainiac", type="primary")
    if go:
        if not password:
            st.error("Enter your password.")
            return
        with st.spinner("Updating your crontab on Brainiac..."):
            result = bc.sync_user(username, password, user_id, mode="brainiac")
        after_use(password, None if result["ok"] else Exception(result["message"]))
        if result["ok"]:
            st.success(result["message"])
            st.rerun()
        st.error(f"Brainiac update failed: {result['message']}")


def _render_history(user_id):
    from core.persistence import get_execution_history
    rows = [r for r in get_execution_history(user_id, limit=20)
            if (r.get("message") or "").startswith("Brainiac cron:")]
    if not rows:
        st.caption("No run results imported yet.")
        return
    st.markdown("**Recent runs** (times in IST)")
    icons = {"SUCCESS": "✅", "WARNING": "⚠️", "SUBMITTED": "🟡"}
    for r in rows:
        st.markdown(f"{icons.get(r['status'], '❌')} {r['executed_at'].replace('T', ' ')} · "
                    f"**{r.get('study') or ''}** {r.get('file_name') or ''} · {r['status']} · "
                    f"{int(r.get('duration_sec') or 0)}s")
