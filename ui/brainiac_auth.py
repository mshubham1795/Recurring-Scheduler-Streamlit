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
