"""
Password field for Brainiac actions: uses the password the user logged in
with (held in memory by core.login_vault) and only asks when there is none,
e.g. after an app restart or a cookie login.
"""
import streamlit as st

from core import login_vault as vault


def _token():
    return st.query_params.get("session_token")


def _user():
    return st.session_state.get("auth_user", "").strip()


def remembered_password():
    return vault.get(_token(), _user())


def password_input(key: str, label: str = None) -> str:
    """Call inside a form. Returns the remembered password or the typed one."""
    pw = vault.get(_token(), _user())
    if pw:
        st.caption("🔑 Using the password you logged in with.")
        return pw
    return st.text_input(label or f"Password for {_user()}", type="password", key=key)


def after_use(password: str, error: Exception = None):
    """Remember a typed password once Brainiac accepted it; forget a rejected one."""
    if error is not None:
        if "login rejected" in str(error).lower() or "authentication" in str(error).lower():
            vault.remove(_token())
        return
    if password and not vault.get(_token(), _user()):
        vault.put(_token(), _user(), password)


# ---- time zone shown at the top of the app ---------------------------------

TZ_SHORT = {"Asia/Kolkata": "IST", "America/Indiana/Indianapolis": "US Eastern", "UTC": "UTC"}


def tz_short(tz: str) -> str:
    from config.constants import CRON_TZ
    tz = tz or CRON_TZ
    return TZ_SHORT.get(tz, tz)


def current_tz() -> str:
    from core.brainiac_cron import get_user_tz
    return get_user_tz(st.session_state.get("user_id"))


def render_tz_bar():
    """Time zone picker under the header; saved per user, so it is kept
    across logins and app restarts."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from core import brainiac_cron as bc

    user_id = st.session_state.get("user_id")
    if not user_id:
        return
    zones = list(bc.TIME_ZONES.values())
    labels = {v: k for k, v in bc.TIME_ZONES.items()}
    saved = bc.get_user_tz(user_id)

    def _changed():
        bc.set_user_tz(user_id, st.session_state["tz_pick"])

    if st.session_state.get("tz_pick") not in zones or st.session_state.get("_tz_user") != user_id:
        st.session_state["tz_pick"] = saved if saved in zones else zones[0]
        st.session_state["_tz_user"] = user_id
    c1, c2, _ = st.columns([2.2, 2, 4])
    with c1:
        st.selectbox("🌐 Your time zone", zones, key="tz_pick", on_change=_changed,
                     format_func=lambda z: labels.get(z, z),
                     help="Times you enter or upload are in this zone. Saved for your Lilly ID.")
    with c2:
        tz = st.session_state["tz_pick"]
        st.markdown(f"<div style='padding-top:34px;color:#555;font-size:13px;'>Now: "
                    f"<b>{datetime.now(ZoneInfo(tz)):%a %d-%b %H:%M}</b> {tz_short(tz)}</div>",
                    unsafe_allow_html=True)


# ---- push schedule changes to Brainiac -------------------------------------

def sync_after_change():
    """In Brainiac mode, update the user's crontab right after a schedule
    change. Without a remembered password the panel above the tabs asks."""
    from core import brainiac_cron as bc
    user_id = st.session_state.get("user_id")
    if not user_id or not bc.brainiac_only():
        return
    pw = vault.get(_token(), _user())
    if not pw:
        st.session_state["_sync_note"] = ("warning", "Saved. Enter your password in the box "
                                                     "above to apply it on Brainiac.")
        return
    with st.spinner("Updating your Brainiac crontab..."):
        res = bc.sync_user(_user(), pw, user_id)
    if res["ok"]:
        note = res["message"] + "".join(f"  \nSkipped: {p}" for p in res["problems"])
        st.session_state["_sync_note"] = ("warning" if res["problems"] else "success", note)
    else:
        after_use(pw, Exception(res["message"]))
        st.session_state["_sync_note"] = ("error", f"Saved in the app, but Brainiac was not updated: "
                                                   f"{res['message']}")


def show_sync_note():
    note = st.session_state.pop("_sync_note", None)
    if note:
        getattr(st, note[0])(note[1])


def run_now_brainiac(path: str, sched_id=None, tz: str = None, then: str = "") -> bool:
    """Start a program on Brainiac now; shows the outcome. Returns True if started."""
    from core import brainiac_cron as bc
    from core.brainiac import describe_error
    pw = vault.get(_token(), _user())
    if not pw:
        st.error("Your password is not available (the app restarted). Log out and log in again.")
        return False
    try:
        with st.spinner("Starting on Brainiac..."):
            bc.run_now(_user(), pw, path, sched_id=sched_id, tz=tz or current_tz(), then=then)
    except Exception as e:
        after_use(pw, e)
        st.error(f"Could not start: {describe_error(e)}")
        return False
    return True
