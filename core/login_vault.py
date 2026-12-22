"""
Login passwords kept in server MEMORY ONLY, so Brainiac (SSH) actions do not
ask for the password again while the user is logged in.

  * Never written to disk, the database or the backup.
  * Encrypted with a random key created when the process starts and held only
    in memory -- an app restart makes everything unreadable and empties the vault.
  * Keyed by the browser's session token: removed on logout, after 24 hours
    without use, or when Brainiac rejects it (e.g. the password was changed).
"""
import threading
from datetime import datetime, timedelta

from cryptography.fernet import Fernet

_IDLE_LIMIT = timedelta(hours=24)


class _Vault:
    def __init__(self):
        self._fernet = Fernet(Fernet.generate_key())   # per-process, memory only
        self._items = {}                                # token -> (username, ciphertext, last_used)
        self._lock = threading.Lock()

    def put(self, token, username, secret):
        if not token or not secret:
            return
        with self._lock:
            self._items[token] = (username.lower(), self._fernet.encrypt(secret.encode()),
                                  datetime.now())

    def get(self, token, username):
        if not token:
            return None
        with self._lock:
            item = self._items.get(token)
            if not item:
                return None
            user, blob, used = item
            if user != (username or "").lower() or datetime.now() - used > _IDLE_LIMIT:
                del self._items[token]
                return None
            self._items[token] = (user, blob, datetime.now())
        return self._fernet.decrypt(blob).decode()

    def remove(self, token):
        with self._lock:
            self._items.pop(token, None)


_vault = _Vault()
put, get, remove = _vault.put, _vault.get, _vault.remove
