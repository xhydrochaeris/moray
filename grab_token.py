"""mitmproxy addon: save the app's login to eel_token.json.  Run: mitmdump -s grab_token.py
Then log out and back in inside the app. Keep that file private."""
import json
import os

from mitmproxy import http


class Grab:
    def response(self, flow: http.HTTPFlow) -> None:
        if "supabase.co/auth/v1/token" not in flow.request.pretty_url or flow.response.status_code != 200:
            return
        data = json.loads(flow.response.get_text())
        keep = {k: data[k] for k in ("access_token", "refresh_token", "expires_at")}
        keep["apikey"] = flow.request.headers.get("apikey", "")
        keep["token_url"] = f"https://{flow.request.pretty_host}/auth/v1/token?grant_type=refresh_token"
        fd = os.open("eel_token.json", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(keep, f)
        print("\n[!] Saved eel_token.json. You can close mitmproxy and the app now.\n")


addons = [Grab()]
