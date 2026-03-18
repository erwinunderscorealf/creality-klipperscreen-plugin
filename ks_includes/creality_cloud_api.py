"""
Creality Cloud REST API client for KlipperScreen.

Handles authentication (email/password login, token caching),
model library browsing, and user gcode file listing.

Credentials are read from ~/creality-klipper-plugin/creality_cloud_user.json
Auth tokens are cached in ~/creality-klipper-plugin/creality_cloud_auth.json
"""

import json
import logging
import os
import time
import uuid

import requests

logger = logging.getLogger("creality_cloud_api")

BASE_URL = "https://model-admin2.creality.com"

_PLUGIN_DIR = os.path.expanduser("~/creality-klipper-plugin")
CREDS_FILE = os.path.join(_PLUGIN_DIR, "creality_cloud_user.json")
AUTH_FILE  = os.path.join(_PLUGIN_DIR, "creality_cloud_auth.json")
DUID_FILE  = os.path.join(_PLUGIN_DIR, "creality_cloud_duid.txt")


class CrealityCloudAPI:
    def __init__(self):
        self._duid = self._get_or_create_duid()
        self._token = None
        self._user_id = None
        self._token_expiry = 0.0
        # Persistent session reuses TCP+TLS connections — critical for speed on Pi
        self._session = requests.Session()
        self._load_auth()

    # ── Device UID ────────────────────────────────────────────────────────────

    def _get_or_create_duid(self):
        if os.path.exists(DUID_FILE):
            with open(DUID_FILE) as f:
                return f.read().strip()
        duid = str(uuid.uuid4()).replace("-", "").upper()
        os.makedirs(_PLUGIN_DIR, exist_ok=True)
        with open(DUID_FILE, "w") as f:
            f.write(duid)
        return duid

    # ── Headers ───────────────────────────────────────────────────────────────

    def _public_headers(self):
        return {
            "Content-Type":    "application/json",
            "__CXY_APP_ID_":   "creality_model",
            "__CXY_DUID_":     self._duid,
            "__CXY_OS_LANG_":  "0",
            "__CXY_OS_VER_":   "1.0.0",
            "__CXY_PLATFORM_": "14",
            "__CXY_REQUESTID_": str(uuid.uuid4()),
        }

    def _auth_headers(self):
        h = self._public_headers()
        h["__CXY_UID_"]   = str(self._user_id)
        h["__CXY_TOKEN_"] = self._token
        return h

    # ── Auth state persistence ────────────────────────────────────────────────

    def _load_auth(self):
        if not os.path.exists(AUTH_FILE):
            return
        try:
            with open(AUTH_FILE) as f:
                data = json.load(f)
            self._token        = data.get("token")
            self._user_id      = data.get("userId")
            self._token_expiry = data.get("expiry", 0.0)
        except Exception as e:
            logger.warning(f"Could not load auth cache: {e}")

    def _save_auth(self):
        os.makedirs(_PLUGIN_DIR, exist_ok=True)
        with open(AUTH_FILE, "w") as f:
            json.dump({
                "token":  self._token,
                "userId": self._user_id,
                "expiry": self._token_expiry,
            }, f)
        os.chmod(AUTH_FILE, 0o600)

    def is_authenticated(self):
        return bool(self._token) and time.time() < self._token_expiry

    def credentials_configured(self):
        return os.path.exists(CREDS_FILE)

    # ── Login ─────────────────────────────────────────────────────────────────

    def login(self):
        if not os.path.exists(CREDS_FILE):
            raise FileNotFoundError(
                f"Credentials not found.\nCreate: {CREDS_FILE}\n"
                '  {"email": "your@email.com", "password": "yourpassword"}'
            )
        with open(CREDS_FILE) as f:
            creds = json.load(f)
        account  = creds.get("email", "")
        password = creds.get("password", "")
        login_type = 2 if "@" in account else 1   # 2=email, 1=phone

        resp = self._session.post(
            f"{BASE_URL}/api/account/loginV2",
            json={"type": login_type, "account": account, "password": password},
            headers=self._public_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(
                f"Login failed (code {data.get('code')}): {data.get('msg', str(data))}"
            )
        result = data["result"]
        self._token        = result["token"]
        self._user_id      = result["userId"]
        self._token_expiry = time.time() + 29 * 86400   # cache 29 days
        self._save_auth()
        logger.info(f"Creality Cloud login OK (userId={self._user_id})")
        return True

    def ensure_authenticated(self):
        if not self.is_authenticated():
            self.login()

    # ── Model library — public (no login required) ────────────────────────────

    def get_categories(self):
        """Returns model-library category list: [{"id":"...", "name":"..."}]"""
        resp = self._session.post(
            f"{BASE_URL}/api/cxy/v2/common/categoryList",
            json={"type": 7},   # type=7 → model library categories (confirmed working)
            headers=self._public_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"categoryList error: {data}")
        return data["result"]["list"]

    def list_category(self, category_id=None, cursor="", limit=20):
        """
        Returns {"list": [...model_groups...], "nextCursor": "..."}
        Each model group: {"id","groupName","covers":[{"url":"..."}],"userInfo":{"nickName":"..."},
                           "categoryName":"...","likeCount":N,...}
        Pass nextCursor as cursor for the next page; empty nextCursor means done.
        category_id: use IDs from get_categories() (type=7 list). Pass None to browse all.
        """
        body = {"cursor": cursor, "limit": limit}
        if category_id is not None:
            body["categoryId"] = str(category_id)
        resp = self._session.post(
            f"{BASE_URL}/api/cxy/v3/model/listCategory",
            json=body,
            headers=self._public_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"listCategory error: {data}")
        return data["result"]

    def search_models(self, keyword, cursor="", limit=20):
        """
        Browse all models filtered by keyword (client-side match on groupName/categoryName).
        Returns {"list": [...], "nextCursor": "..."} — same shape as list_category.
        Note: the Creality Cloud search REST endpoint returns 'Invalid Parameter' with all
        known parameter shapes; we browse-all and filter locally instead.
        """
        result = self.list_category(category_id=None, cursor=cursor, limit=limit)
        kw = keyword.lower()
        result["list"] = [
            m for m in result["list"]
            if kw in m.get("groupName", "").lower()
            or kw in m.get("categoryName", "").lower()
        ]
        return result

    def get_model_files(self, model_id, cursor="", limit=50):
        """
        Returns list of file dicts:
        [{"id","fileName","fileSize","coverUrl"}]
        """
        resp = self._session.post(
            f"{BASE_URL}/api/cxy/v3/model/fileList",
            json={"cursor": cursor, "limit": limit, "modelId": model_id},
            headers=self._public_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"fileList error: {data}")
        return data["result"]["list"]

    def get_model_file_download_url(self, file_id):
        """Requires authentication. Returns a signed download URL string."""
        self.ensure_authenticated()
        resp = self._session.post(
            f"{BASE_URL}/api/cxy/v3/model/fileDownload",
            json={"id": file_id},
            headers=self._auth_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"fileDownload error: {data}")
        return data["result"]["signUrl"]

    # ── User gcode cloud library — requires login ─────────────────────────────

    def list_my_gcodes(self, page=1, page_size=20):
        """
        Returns {"count": N, "list": [...]}
        Each gcode: {"id","name","size","thumbnail","downloadLink"}
        """
        self.ensure_authenticated()
        resp = self._session.post(
            f"{BASE_URL}/api/cxy/v2/gcode/ownerList",
            json={"page": page, "pageSize": page_size, "isUpload": True},
            headers=self._auth_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"ownerList error: {data}")
        return data["result"]
