"""Local stand-ins for the outside services TryPost talks to.

One small server that answers for Bluesky, Mastodon, Threads, LinkedIn, Facebook, X, an AI text
provider, a photo library, a news feed, link pages and a webhook receiver. Nothing leaves the machine.
What was posted is kept in /data/state.json so that lists and counts add up after a restart.
"""
import base64, hashlib, json, os, random, re, struct, threading, time, zlib
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

STATE = os.environ.get("STATE_FILE", "/data/state.json")
LOCK = threading.RLock()
S = {"records": {}, "notes": {}, "statuses": {}, "threads": {}, "graph": {}, "linkedin": [], "tweets": {}, "convos": {}, "hooks": [], "users": {}, "seq": 1000}
try:
    with open(STATE) as f:
        S.update(json.load(f))
except (OSError, ValueError):
    pass
DIRTY = threading.Event()


def saver():
    while True:
        DIRTY.wait()
        time.sleep(2)
        DIRTY.clear()
        with LOCK:
            body = json.dumps(S)
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE + ".tmp", "w") as f:
            f.write(body)
        os.replace(STATE + ".tmp", STATE)


def now(delta=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=delta)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def h(text, n=24):
    return base64.b32encode(hashlib.sha256(text.encode()).digest()).decode().lower()[:n]


def num(text, low, high):
    return low + int(hashlib.sha256(text.encode()).hexdigest()[:12], 16) % (high - low)


def b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def token(sub, scope, minutes):
    return ".".join([b64({"alg": "HS256", "typ": "JWT"}), b64({"sub": sub, "scope": scope, "iat": int(time.time()), "exp": int(time.time()) + minutes * 60, "jti": h(str(time.time_ns()), 8)}), h(sub + str(time.time_ns()), 43)])


def sub(auth):
    try:
        part = auth.split()[1].split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["sub"]
    except Exception:
        return ""


def tid():
    chars = "234567abcdefghijklmnopqrstuvwxyz"
    n = time.time_ns() // 1000 << 10 | random.getrandbits(10)
    out = ""
    for _ in range(13):
        out = chars[n & 31] + out
        n >>= 5
    return out


def seq():
    with LOCK:
        S["seq"] += 1
        DIRTY.set()
        return S["seq"]


def picture(name, w=640, hgt=400):
    r, g, b = (num(name + c, 40, 220) for c in "rgb")
    row = b"\0" + b"".join(bytes(((r + x // 8) % 256, g, b)) for x in range(w))
    raw = zlib.compress(row * hgt, 6)
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, hgt, 8, 2, 0, 0, 0)) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


PEOPLE = [("Lena Vogt", "lena"), ("Tomás Ibarra", "tomas"), ("Aiko Mori", "aiko"), ("Sam O'Neil", "samoneil"), ("Priya Raman", "priya")]
SAYS = ["Love this!", "When does it open?", "Is there a version for small teams?", "Schöne Farben 🎨", "Can you ship to Lisbon?", "This link did not work for me."]
NEWS = ["Five small habits of calm teams", "What we learned from 200 newsletters", "Café culture and remote work", "Why your best post is short", "A field guide to colour contrast", "Planning a launch in eleven steps",
        "The quiet return of the blog", "How to photograph soup", "Notes on writing alt text", "Measuring what matters, slowly"]


def bsky_user(did):
    return S["users"].get(did) or {"did": did, "handle": "someone.example.com", "displayName": "Someone"}


def bsky_view(uri):
    rec = S["records"].get(uri)
    if not rec:
        return None
    did = uri.split("/")[2]
    age = max(0, time.time() - rec["at"])
    return {"uri": uri, "cid": rec["cid"], "author": bsky_user(did), "record": rec["value"], "indexedAt": rec["indexedAt"],
            "likeCount": min(num(uri + "l", 3, 60), int(age // 20)), "repostCount": min(num(uri + "r", 0, 12), int(age // 60)), "replyCount": min(1, int(age // 90)), "quoteCount": 0, "bookmarkCount": 0}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "outside"
    sys_version = ""

    def log_message(self, fmt, *args):
        print(self.headers.get("Host", "-") if hasattr(self, "headers") and self.headers else "-", fmt % args, flush=True)

    def send(self, body=None, status=200, headers=None, kind="application/json"):
        data = body if isinstance(body, bytes) else (body.encode() if isinstance(body, str) else json.dumps(body if body is not None else {}).encode())
        self.send_response(status)
        self.send_header("Content-Type", kind)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            out = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0], 16)
                out += self.rfile.read(size)
                self.rfile.readline()
                if not size:
                    return out
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def handle_any(self):
        raw = self.body()
        url = urlsplit(self.path)
        self.q = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        self.multi = parse_qs(url.query)
        kind = self.headers.get("Content-Type", "")
        self.data = {}
        if "json" in kind:
            try:
                self.data = json.loads(raw or b"{}")
            except ValueError:
                pass
        elif "x-www-form-urlencoded" in kind:
            self.data = {k: v[-1] for k, v in parse_qs(raw.decode(errors="replace")).items()}
        self.raw = raw
        host = self.headers.get("Host", "").split(":")[0].split(".")[0]
        path = unquote(url.path)
        fn = getattr(self, "at_" + host, None)
        if fn is None:
            return self.send({"error": "unknown host " + host}, 404)
        with LOCK:
            fn(path)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = handle_any

    # ---- Bluesky ---------------------------------------------------------------------------
    def session(self, did):
        u = bsky_user(did)
        return {"did": did, "handle": u["handle"], "email": u["handle"].split(".")[0] + "@example.com", "emailConfirmed": True, "active": True,
                "accessJwt": token(did, "com.atproto.appPassPrivileged", 120), "refreshJwt": token(did, "com.atproto.refresh", 86400)}

    def at_bluesky(self, path):
        if path.startswith("/did:plc:"):
            did = path[1:]
            return self.send({"id": did, "alsoKnownAs": ["at://" + bsky_user(did)["handle"]], "service": [{"id": "#atproto_pds", "type": "AtprotoPersonalDataServer", "serviceEndpoint": "http://bluesky.outside"}]})
        if path.startswith("/avatar/"):
            return self.send(picture(path, 96, 96), kind="image/png")
        if not path.startswith("/xrpc/"):
            return self.send({"error": "NotFound"}, 404)
        m, me = path[6:], sub(self.headers.get("Authorization", ""))
        q, d = self.q, self.data
        if m == "com.atproto.server.createSession":
            handle = str(d.get("identifier", "")).lstrip("@").lower()
            if len(str(d.get("password", ""))) < 8 or "wrong" in d["password"]:
                return self.send({"error": "AuthenticationRequired", "message": "Invalid identifier or password"}, 401)
            did = "did:plc:" + h(handle)
            S["users"].setdefault(did, {"did": did, "handle": handle, "displayName": handle.split(".")[0].replace("-", " ").title(), "avatar": "http://bluesky.outside/avatar/" + h(handle, 8)})
            DIRTY.set()
            return self.send(self.session(did))
        if m == "com.atproto.server.refreshSession":
            return self.send(self.session(me)) if me else self.send({"error": "ExpiredToken", "message": "Token has expired"}, 400)
        if m == "app.bsky.actor.getProfile":
            did = q.get("actor", me)
            u = bsky_user(did)
            posts = [r for r in S["records"] if r.split("/")[2] == did]
            return self.send({**u, "followersCount": num(did, 200, 9000) + len(posts) * 2, "followsCount": num(did + "f", 50, 600), "postsCount": len(posts)})
        if m == "com.atproto.identity.resolveHandle":
            if "nobody" in q.get("handle", ""):
                return self.send({"error": "InvalidRequest", "message": "Unable to resolve handle"}, 400)
            return self.send({"did": "did:plc:" + h(q.get("handle", ""))})
        if m == "app.bsky.feed.getPosts":
            return self.send({"posts": [v for v in map(bsky_view, self.multi.get("uris", []) + self.multi.get("uris[]", []) + [v[0] for k, v in self.multi.items() if re.match(r"uris\[\d+\]", k)]) if v]})
        if m == "app.bsky.feed.getPostThread":
            v = bsky_view(q.get("uri", ""))
            if not v:
                return self.send({"error": "NotFound", "message": "Post not found"}, 400)
            kids = [bsky_view(u) for u, r in S["records"].items() if (r["value"].get("reply") or {}).get("parent", {}).get("uri") == q["uri"]]
            return self.send({"thread": {"$type": "app.bsky.feed.defs#threadViewPost", "post": v, "replies": [{"$type": "app.bsky.feed.defs#threadViewPost", "post": k} for k in kids]}})
        if not me:
            return self.send({"error": "AuthMissing", "message": "Authentication Required"}, 401)
        if m == "com.atproto.server.getSession":
            s = self.session(me)
            return self.send({k: s[k] for k in ("did", "handle", "email", "emailConfirmed", "active")})
        if m == "com.atproto.repo.uploadBlob":
            return self.send({"blob": {"$type": "blob", "ref": {"$link": "bafkrei" + hashlib.sha256(self.raw).hexdigest()[:52]}, "mimeType": self.headers.get("Content-Type"), "size": len(self.raw)}})
        if m == "com.atproto.repo.createRecord":
            rec, key = d.get("record", {}), d.get("rkey") or tid()
            if len(rec.get("text", "")) > 600:
                return self.send({"error": "InvalidRequest", "message": "Invalid app.bsky.feed.post record: Record/text must not be longer than 300 graphemes"}, 400)
            if num("bad day" + rec.get("text", ""), 0, 30) == 0 and rec.get("text") not in S.setdefault("refused", []):   # now and then it fails the first time
                S["refused"] = S["refused"][-200:] + [rec.get("text")]
                return self.send({"error": "InternalServerError", "message": "Internal Server Error"}, 500)
            uri = f"at://{me}/{d.get('collection')}/{key}"
            cid = "bafyrei" + h(json.dumps(rec) + key, 52)
            S["records"][uri] = {"value": rec, "cid": cid, "at": time.time(), "indexedAt": now()}
            if not rec.get("reply") and num(uri, 0, 3) == 0:   # every third post gets an answer from somebody
                name, short = PEOPLE[num(uri + "p", 0, len(PEOPLE))]
                other = "did:plc:" + h(short)
                S["users"].setdefault(other, {"did": other, "handle": short + ".example.com", "displayName": name, "avatar": "http://bluesky.outside/avatar/" + short})
                k2 = tid()
                ref = {"uri": uri, "cid": cid}
                val = {"$type": "app.bsky.feed.post", "text": SAYS[num(uri + "s", 0, len(SAYS))], "createdAt": now(5), "reply": {"root": ref, "parent": ref}}
                ruri = f"at://{other}/app.bsky.feed.post/{k2}"
                S["records"][ruri] = {"value": val, "cid": "bafyrei" + h(ruri, 52), "at": time.time() + 5, "indexedAt": now(5)}
                S["notes"].setdefault(me, []).append(ruri)
            DIRTY.set()
            return self.send({"uri": uri, "cid": cid, "commit": {"cid": "bafyrei" + h(uri, 52), "rev": key}, "validationStatus": "valid"})
        if m == "com.atproto.repo.deleteRecord":
            S["records"].pop(f"at://{me}/{d.get('collection')}/{d.get('rkey')}", None)
            DIRTY.set()
            return self.send({})
        if m in ("com.atproto.repo.listRecords", "app.bsky.notification.listNotifications"):
            limit, start = int(q.get("limit", 50)), int(q.get("cursor") or 0)
            if m.endswith("listRecords"):
                rows = sorted(((r["at"], {"uri": u, "cid": r["cid"], "value": r["value"]}) for u, r in S["records"].items() if u.startswith(f"at://{q.get('repo')}/{q.get('collection')}/")), key=lambda x: -x[0])
                name = "records"
            else:
                rows = []
                for u in S["notes"].get(me, []):
                    r = S["records"].get(u)
                    if r and r["at"] <= time.time():
                        rows.append((r["at"], {"uri": u, "cid": r["cid"], "author": bsky_user(u.split("/")[2]), "reason": "reply", "reasonSubject": r["value"]["reply"]["parent"]["uri"], "record": r["value"], "isRead": False, "indexedAt": r["indexedAt"]}))
                rows.sort(key=lambda x: -x[0])
                name = "notifications"
            page = [x[1] for x in rows[start:start + limit]]
            return self.send({name: page, **({"cursor": str(start + limit)} if len(rows) > start + limit else {})})
        if m.startswith("chat.bsky.convo."):
            convo = S["convos"].setdefault(me, {"at": now(), "messages": [{"id": tid(), "text": "Hello, do you also work with schools?", "from": "lena", "sentAt": now()}]})
            DIRTY.set()
            other = {"did": "did:plc:" + h("lena"), "handle": "lena.example.com", "displayName": "Lena Vogt"}
            def view(x):
                return {"$type": "chat.bsky.convo.defs#messageView", "id": x["id"], "rev": x["id"], "text": x["text"], "sender": {"did": other["did"] if x["from"] == "lena" else me}, "sentAt": x["sentAt"]}
            if m.endswith("listConvos"):
                return self.send({"convos": [{"id": "c" + h(me, 12), "rev": convo["messages"][-1]["id"], "members": [bsky_user(me), other], "muted": False, "status": "accepted", "unreadCount": 1, "lastMessage": view(convo["messages"][-1])}]})
            if m.endswith("getMessages"):
                return self.send({"messages": [view(x) for x in reversed(convo["messages"])]})
            if m.endswith("sendMessage"):
                x = {"id": tid(), "text": d.get("message", {}).get("text", ""), "from": "me", "sentAt": now()}
                convo["messages"].append(x)
                return self.send(view(x))
        return self.send({"error": "MethodNotImplemented", "message": "Method Not Implemented"}, 501)

    # ---- Mastodon --------------------------------------------------------------------------
    def at_mastodon(self, path):
        q, d = self.q, self.data
        if path == "/oauth/authorize":
            who = q.get("who", "garden")
            return self.send(b"", 302, {"Location": f"{q['redirect_uri']}?code={who}-{h(str(time.time_ns()), 10)}&state={q.get('state', '')}"})
        if path == "/oauth/token":
            return self.send({"access_token": "mtok-" + d.get("code", "x").split("-")[0] + "-" + h(str(time.time_ns()), 24), "token_type": "Bearer", "scope": "read:accounts read:statuses read:notifications write:statuses write:media", "created_at": int(time.time())})
        if path == "/api/v1/apps":
            n = seq()
            return self.send({"id": str(n), "name": d.get("client_name"), "client_id": h("c%d" % n, 40), "client_secret": h("s%d" % n, 40), "redirect_uri": d.get("redirect_uris")})
        if path in ("/api/v2/instance", "/api/v1/instance"):
            return self.send({"domain": "mastodon.outside", "title": "Outside", "version": "4.5.2", "configuration": {"statuses": {"max_characters": 500, "max_media_attachments": 4, "characters_reserved_per_url": 23}, "polls": {"max_options": 4, "max_characters_per_option": 50, "min_expiration": 300, "max_expiration": 2629746}, "media_attachments": {"image_size_limit": 16777216, "video_size_limit": 103809024}}})
        auth = self.headers.get("Authorization", "")
        who = auth.split("mtok-")[1].split("-")[0] if "mtok-" in auth else "garden"
        ident = str(num("m" + who, 10**8, 10**9))
        account = {"id": ident, "username": who, "acct": who, "display_name": who.title() + " on Mastodon", "avatar": "http://mastodon.outside/avatar/" + who + ".png", "url": "http://mastodon.outside/@" + who, "followers_count": num(who, 90, 4000), "statuses_count": sum(1 for s in S["statuses"].values() if s["account"]["id"] == ident)}
        if path.startswith("/avatar/"):
            return self.send(picture(path, 96, 96), kind="image/png")
        if path == "/api/v1/accounts/verify_credentials":
            return self.send({**account, "source": {"privacy": "public"}})
        if path in ("/api/v2/media", "/api/v1/media"):
            n = str(seq())
            return self.send({"id": n, "type": "image", "url": f"http://mastodon.outside/media/{n}.png", "preview_url": f"http://mastodon.outside/media/{n}.png", "description": None})
        if path.startswith("/api/v1/media/"):
            return self.send({"id": path.split("/")[-1], "type": "image", "url": "http://mastodon.outside/media/x.png"})
        if path == "/api/v1/statuses" and self.command == "POST":
            text = d.get("status") or ""
            if len(re.sub(r"https?://\S+", "x" * 23, text)) > 500:
                return self.send({"error": "Validation failed: Text character limit of 500 exceeded"}, 422)
            key = self.headers.get("Idempotency-Key")
            for s in S["statuses"].values():
                if key and s.get("_key") == key:
                    return self.send(s)
            n = str(115000000000000000 + seq())
            s = {"id": n, "_key": key, "uri": f"http://mastodon.outside/users/{who}/statuses/{n}", "url": f"http://mastodon.outside/@{who}/{n}", "created_at": now(), "content": "<p>" + text.replace("&", "&amp;").replace("<", "&lt;") + "</p>", "visibility": d.get("visibility") or "public", "spoiler_text": d.get("spoiler_text") or "", "in_reply_to_id": d.get("in_reply_to_id"), "media_attachments": [{"id": str(i), "type": "image", "url": f"http://mastodon.outside/media/{i}.png", "preview_url": f"http://mastodon.outside/media/{i}.png"} for i in (d.get("media_ids") or [])], "account": account, "replies_count": 0, "reblogs_count": num(n, 0, 9), "favourites_count": num(n + "f", 0, 30), "poll": {"id": n, "expires_at": now(86400), "expired": False, "multiple": bool(d["poll"].get("multiple")), "votes_count": 0, "voters_count": 0, "options": [{"title": o, "votes_count": 0} for o in d["poll"].get("options", [])]} if d.get("poll") else None}
            S["statuses"][n] = s
            DIRTY.set()
            return self.send(s)
        if path == "/api/v1/statuses":
            ids = [v for k, vs in self.multi.items() if k.startswith("id") for v in vs]
            return self.send([S["statuses"][i] for i in ids if i in S["statuses"]])
        m = re.match(r"/api/v1/statuses/(\d+)$", path)
        if m:
            return self.send(S["statuses"][m[1]]) if m[1] in S["statuses"] else self.send({"error": "Record not found"}, 404)
        m = re.match(r"/api/v1/accounts/(\d+)(/statuses)?$", path)
        if m and m[2]:
            rows = [s for s in S["statuses"].values() if s["account"]["id"] == m[1] and (not q.get("max_id") or int(s["id"]) < int(q["max_id"]))]
            return self.send(sorted(rows, key=lambda s: -int(s["id"]))[:int(q.get("limit", 20))])
        if m:
            return self.send(account)
        if path in ("/api/v1/notifications", "/api/v1/conversations"):
            return self.send([])
        return self.send({"error": "Not Found"}, 404)

    # ---- Threads ---------------------------------------------------------------------------
    def at_threads(self, path):
        q, d = self.q, self.data
        if path == "/oauth/authorize":
            return self.send(b"", 302, {"Location": f"{q['redirect_uri']}?code=th-{h(str(time.time_ns()), 12)}&state={q.get('state', '')}"})
        if path == "/oauth/access_token":
            return self.send({"access_token": "THshort" + h(d.get("code", ""), 20), "user_id": num("threads", 10**9, 10**10)})
        if path in ("/access_token", "/refresh_access_token"):
            return self.send({"access_token": "THlong" + h(str(time.time_ns()), 40), "token_type": "bearer", "expires_in": 5184000})
        path = re.sub(r"^/v[\d.]+", "", path)
        uid = str(num("threads", 10**9, 10**10))
        if path == "/debug_token":
            return self.send({"data": {"is_valid": True, "scopes": ["threads_basic", "threads_content_publish", "threads_manage_insights", "threads_manage_replies"], "user_id": uid}})
        if path == f"/{uid}/threads" and self.command == "POST":
            n = str(17900000000000000 + seq())
            S["threads"][n] = {"id": n, "kind": "container", "text": d.get("text"), "media_type": d.get("media_type"), "image_url": d.get("image_url"), "children": d.get("children")}
            DIRTY.set()
            return self.send({"id": n})
        if path == f"/{uid}/threads_publish":
            c = S["threads"].get(str(d.get("creation_id")))
            if not c or c["kind"] == "done":
                return self.send({"error": {"message": "The requested resource does not exist", "type": "OAuthException", "code": 24, "error_subcode": 4279009}}, 400)
            n = str(18000000000000000 + seq())
            c["kind"] = "done"
            S["threads"][n] = {**c, "id": n, "kind": "post", "timestamp": now()[:-5] + "+0000", "permalink": "http://threads.outside/@studio/post/" + h(n, 11), "username": "studio"}
            DIRTY.set()
            return self.send({"id": n})
        if path == f"/{uid}/threads":
            rows = sorted((t for t in S["threads"].values() if t["kind"] == "post"), key=lambda t: -int(t["id"]))
            return self.send({"data": [{**t, "media_product_type": "THREADS", "media_type": "TEXT_POST" if t["media_type"] == "TEXT" else t["media_type"], "media_url": t.get("image_url")} for t in rows[:int(q.get("limit", 25))]], "paging": {}})
        if path.endswith("_insights") or path.endswith("/insights"):
            return self.send({"data": [{"name": n, "period": "lifetime" if n != "views" else "day", "values": [{"value": num(path + n, 0, 50)}], "total_value": {"value": num(path + n, 5, 900)}} for n in q.get("metric", "views").split(",")]})
        if path.endswith("publishing_limit"):
            return self.send({"data": [{"quota_usage": 3, "config": {"quota_total": 250, "quota_duration": 86400}}]})
        if path in ("/me", f"/{uid}"):
            return self.send({"id": uid, "username": "studio", "name": "Studio Nord", "threads_profile_picture_url": "http://bluesky.outside/avatar/studio"})
        t = S["threads"].get(path[1:])
        if t:
            return self.send({"id": t["id"], "status": "FINISHED"} if t["kind"] != "post" else t)
        return self.send({"error": {"message": "Unsupported get request", "type": "GraphMethodException", "code": 100}}, 400)

    # ---- LinkedIn --------------------------------------------------------------------------
    def at_linkedin(self, path):
        d = self.data
        if path == "/rest/posts" and self.command == "POST":
            n = f"urn:li:share:{7280000000000000000 + seq()}"
            S["linkedin"].append({"id": n, "author": d.get("author"), "commentary": d.get("commentary"), "content": d.get("content"), "lifecycleState": "PUBLISHED", "createdAt": int(time.time() * 1000), "publishedAt": int(time.time() * 1000)})
            DIRTY.set()
            return self.send(b"", 201, {"x-restli-id": n, "x-li-uuid": h(n, 22)})
        if path == "/rest/posts":
            return self.send({"elements": [p for p in reversed(S["linkedin"]) if p["author"] == self.q.get("author")][:int(self.q.get("count", 10))], "paging": {"start": 0, "count": 10, "links": []}})
        m = re.match(r"/rest/(images|documents|videos)$", path)
        if m and self.q.get("action") == "initializeUpload":
            n = f"urn:li:{m[1][:-1]}:C4E{h(str(time.time_ns()), 16)}"
            return self.send({"value": {"uploadUrl": "http://linkedin.outside/upload/" + n.split(":")[-1], "uploadUrlExpiresAt": int(time.time() * 1000) + 86400000, m[1][:-1]: n}})
        m = re.match(r"/rest/(images|documents|videos)/(.+)", path)
        if m:
            return self.send({"id": m[2], "status": "AVAILABLE", "owner": "urn:li:organization:5005", "downloadUrl": "http://linkedin.outside/dl.png"})
        if path.startswith("/upload/"):
            return self.send(b"", 201, {"ETag": '"' + h(str(len(self.raw)), 16) + '"'})
        if path.endswith("/comments"):
            return self.send({"id": str(seq())}, 201, {"x-restli-id": str(seq())})
        if path == "/v2/userinfo":
            return self.send({"sub": "li-77", "name": "Marta Lindqvist", "email": "marta@example.com"})
        if path == "/rest/organizationAcls":
            return self.send({"elements": [{"role": "ADMINISTRATOR", "state": "APPROVED", "organization": "urn:li:organization:5005"}], "paging": {"start": 0, "count": 10}})
        if path.startswith("/rest/networkSizes"):
            return self.send({"firstDegreeSize": 1840})
        if path == "/oauth/v2/accessToken":
            return self.send({"access_token": "li-" + h(str(time.time_ns()), 40), "expires_in": 5184000, "refresh_token": "lir-" + h(str(time.time_ns()), 40), "refresh_token_expires_in": 31536000})
        return self.send({"elements": [], "paging": {"start": 0, "count": 10}})

    # ---- Facebook --------------------------------------------------------------------------
    def at_facebook(self, path):
        q, d = self.q, self.data
        path = re.sub(r"^/v[\d.]+", "", path)
        if path in ("/me", "/901"):
            return self.send({"id": "901", "name": "Studio Nord", "followers_count": 5210, "fan_count": 5100})
        if path == "/me/permissions":
            return self.send({"data": [{"permission": p, "status": "granted"} for p in ("public_profile", "pages_show_list", "pages_read_engagement", "pages_manage_posts", "read_insights")]})
        m = re.match(r"/(\d+)/(feed|photos)$", path)
        if m and self.command == "POST":
            n = str(122000000000000 + seq())
            pid = f"{m[1]}_{n}"
            if m[2] == "feed" or d.get("published") != "false":
                S["graph"][pid] = {"id": pid, "message": d.get("message") or d.get("caption") or "", "created_time": now()[:-5] + "+0000", "permalink_url": f"http://facebook.outside/{m[1]}/posts/{n}", "status_type": "mobile_status_update" if m[2] == "feed" else "added_photos", "from": {"id": m[1]}}
                DIRTY.set()
            return self.send({"id": pid if m[2] == "feed" else n, **({"post_id": pid} if m[2] == "photos" else {})})
        if path.endswith("/published_posts"):
            return self.send({"data": sorted(S["graph"].values(), key=lambda p: p["id"], reverse=True)[:int(q.get("limit", 25))], "paging": {}})
        if path.endswith("/insights"):
            return self.send({"data": [{"name": n, "period": "lifetime", "values": [{"value": num(path + n, 5, 900)}]} for n in q.get("metric", "post_impressions").split(",")]})
        if path[1:] in S["graph"]:
            p = S["graph"][path[1:]]
            return self.send({**p, "reactions": {"data": [], "summary": {"total_count": num(path, 0, 40)}}, "comments": {"data": [], "summary": {"total_count": num(path + "c", 0, 9)}}, "shares": {"count": num(path + "s", 0, 5)}})
        return self.send({"error": {"message": "Unsupported request", "type": "GraphMethodException", "code": 100, "fbtrace_id": h(path, 11)}}, 400)

    # ---- X ---------------------------------------------------------------------------------
    def at_x(self, path):
        d = self.data
        path = re.sub(r"^/2", "", path)
        if path == "/tweets" and self.command == "POST":
            if any(t["text"] == d.get("text") for t in S["tweets"].values()) or num("rule" + d.get("text", ""), 0, 14) == 0:
                return self.send({"title": "Forbidden", "status": 403, "type": "about:blank", "detail": "You are not allowed to create a Tweet with duplicate content."}, 403)
            n = str(1990000000000000000 + seq())
            S["tweets"][n] = {"id": n, "text": d.get("text", ""), "created_at": now(), "author_id": "3301", "edit_history_tweet_ids": [n], "public_metrics": {"like_count": num(n, 0, 40), "reply_count": num(n + "r", 0, 6), "retweet_count": num(n + "t", 0, 9), "quote_count": 0, "bookmark_count": 1, "impression_count": num(n + "i", 50, 5000)}}
            DIRTY.set()
            return self.send({"data": {k: S["tweets"][n][k] for k in ("id", "text", "edit_history_tweet_ids")}}, 201)
        user = {"id": "3301", "username": "studio_nord", "name": "Studio Nord", "verified": False, "verified_type": "none", "subscription_type": "None", "public_metrics": {"followers_count": 1204, "following_count": 80, "tweet_count": len(S["tweets"])}}
        if path in ("/users/me", "/users/3301"):
            return self.send({"data": user})
        if path == "/users/3301/tweets":
            rows = sorted(S["tweets"].values(), key=lambda t: -int(t["id"]))[:int(self.q.get("max_results", 10))]
            return self.send({"data": rows, "meta": {"result_count": len(rows)}})
        if path == "/tweets":
            return self.send({"data": [S["tweets"][i] for i in self.q.get("ids", "").split(",") if i in S["tweets"]]})
        if path == "/media/upload":
            return self.send({"data": {"id": str(seq()), "media_key": "3_" + str(seq()), "size": len(self.raw), "expires_after_secs": 86400}})
        if path == "/media/metadata":
            return self.send({"data": {"id": d.get("id")}})
        if path == "/oauth2/token":
            return self.send({"token_type": "bearer", "expires_in": 7200, "access_token": "x-" + h(str(time.time_ns()), 40), "refresh_token": "xr-" + h(str(time.time_ns()), 40), "scope": "tweet.read tweet.write users.read media.write offline.access"})
        return self.send({"title": "Not Found Error", "status": 404}, 404)

    # ---- AI text ---------------------------------------------------------------------------
    def fill(self, schema, words, name="text"):
        kind = schema.get("type")
        if isinstance(kind, list):
            kind = kind[0]
        if schema.get("enum"):
            return schema["enum"][0]
        if kind == "object":
            return {k: self.fill(v, words, k) for k, v in (schema.get("properties") or {}).items()}
        if kind == "array":
            return [self.fill(schema.get("items", {}), words + " %d" % (i + 1), name) for i in range(max(3, schema.get("minItems", 0)))]
        if kind in ("integer", "number"):
            return 1
        if kind == "boolean":
            return True
        return (words[:1].upper() + words[1:])[:180]

    def at_ai(self, path):
        d = self.data
        if path.endswith("/models"):
            return self.send({"object": "list", "data": [{"id": "small-text", "object": "model"}]})
        asked = ""
        for m in d.get("messages", []):
            if m.get("role") == "user":
                c = m.get("content")
                asked = c if isinstance(c, str) else " ".join(p.get("text", "") for p in c if isinstance(p, dict))
        words = " ".join(re.findall(r"[\w'’-]+", asked)[-14:]) or "a short post"
        schema = ((d.get("response_format") or {}).get("json_schema") or {}).get("schema")
        text = json.dumps(self.fill(schema, words), ensure_ascii=False) if schema else words[:1].upper() + words[1:] + ". Tell us what you think! ✨"
        usage = {"prompt_tokens": len(asked) // 4 + 20, "completion_tokens": len(text) // 4, "total_tokens": len(asked) // 4 + 20 + len(text) // 4}
        base = {"id": "chatcmpl-" + h(str(time.time_ns()), 24), "created": int(time.time()), "model": d.get("model", "small-text")}
        time.sleep(0.15)
        if d.get("stream"):
            out = ""
            for piece in re.findall(r"\S+\s*", text):
                out += "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"role": "assistant", "content": piece}, "finish_reason": None}]}) + "\n\n"
            out += "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": usage}) + "\n\ndata: [DONE]\n\n"
            return self.send(out, kind="text/event-stream")
        return self.send({**base, "object": "chat.completion", "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}], "usage": usage})

    # ---- Photo library ---------------------------------------------------------------------
    def at_photos(self, path):
        if path.startswith("/img/"):
            return self.send(picture(path), kind="image/png")
        page, per = int(self.q.get("page", 1)), int(self.q.get("per_page", 20))
        term = self.q.get("query", "popular")
        def photo(i):
            n = h(f"{term}{i}", 11)
            u = f"http://photos.outside/img/{n}"
            return {"id": n, "width": 640, "height": 400, "color": "#6699aa", "description": f"{term} {i}", "alt_description": f"a photo of {term} number {i}", "urls": {"raw": u, "full": u, "regular": u, "small": u, "thumb": u}, "links": {"html": f"http://photos.outside/photos/{n}", "download": u, "download_location": f"http://photos.outside/photos/{n}/download"}, "user": {"name": PEOPLE[i % 5][0], "username": PEOPLE[i % 5][1], "links": {"html": "http://photos.outside/@" + PEOPLE[i % 5][1]}}}
        if path == "/search/photos":
            total = 0 if "zzz" in term else 57
            rows = [photo(i) for i in range((page - 1) * per, min(total, page * per))]
            return self.send({"total": total, "total_pages": -(-total // per), "results": rows})
        if path == "/photos":
            return self.send([photo(i) for i in range((page - 1) * per, page * per)])
        return self.send({"url": "http://photos.outside/img/x"})

    # ---- News feeds and pages to link to ------------------------------------------------------
    def at_news(self, path):
        base = "http://news.outside"
        if path.startswith("/img/"):
            return self.send(picture(path), kind="image/png")
        m = re.match(r"/(\w+)/(feed\.xml|atom\.xml|feed\.json)$", path)
        hour = int(time.time() // 1800)
        def items(site):
            for i in range(14):
                k = hour - i
                yield k, NEWS[(k + num(site, 0, 9)) % len(NEWS)] + f" ({k % 1000})", datetime.fromtimestamp(k * 1800, timezone.utc)
        if m and m[2] == "feed.xml":
            rows = "".join(f"<item><title>{t}</title><link>{base}/{m[1]}/{k}</link><guid>{base}/{m[1]}/{k}</guid><pubDate>{at.strftime('%a, %d %b %Y %H:%M:%S +0000')}</pubDate><description>&lt;p&gt;A short note about {t.lower()}.&lt;/p&gt;</description><enclosure url=\"{base}/img/{k}.png\" type=\"image/png\" length=\"2000\"/></item>" for k, t, at in items(m[1]))
            return self.send(f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>{m[1].title()} Weekly</title><link>{base}/{m[1]}</link><description>News from {m[1]}</description>{rows}</channel></rss>', kind="application/rss+xml; charset=utf-8")
        if m and m[2] == "atom.xml":
            rows = "".join(f'<entry><title>{t}</title><id>{base}/{m[1]}/{k}</id><link href="{base}/{m[1]}/{k}"/><updated>{at.strftime("%Y-%m-%dT%H:%M:%SZ")}</updated><summary>About {t.lower()}.</summary></entry>' for k, t, at in items(m[1]))
            return self.send(f'<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom"><title>{m[1].title()} Journal</title><id>{base}/{m[1]}</id><link href="{base}/{m[1]}"/><updated>{now()}</updated>{rows}</feed>', kind="application/atom+xml; charset=utf-8")
        if m:
            return self.send({"version": "https://jsonfeed.org/version/1.1", "title": m[1].title() + " Notes", "home_page_url": f"{base}/{m[1]}", "items": [{"id": f"{base}/{m[1]}/{k}", "url": f"{base}/{m[1]}/{k}", "title": t, "content_text": f"About {t.lower()}.", "date_published": at.strftime("%Y-%m-%dT%H:%M:%SZ"), "image": f"{base}/img/{k}.png"} for k, t, at in items(m[1])]}, kind="application/feed+json")
        if "missing" in path:
            return self.send("<h1>Not found</h1>", 404, kind="text/html")
        m = re.match(r"/(\w+)/([\w-]+)$", path)
        title = NEWS[num(path, 0, len(NEWS))] if m else "Outside News"
        return self.send(f'<!doctype html><html><head><title>{title}</title><meta property="og:title" content="{title}"><meta property="og:description" content="A page about {title.lower()} &amp; more."><meta property="og:image" content="{base}/img/{h(path, 6)}.png"><link rel="alternate" type="application/rss+xml" href="{base}/garden/feed.xml"></head><body><h1>{title}</h1></body></html>', kind="text/html; charset=utf-8")

    def at_favicons(self, path):
        return self.send(picture(path, 32, 32), kind="image/png")

    # ---- A customer's webhook receiver ---------------------------------------------------------
    def at_hooks(self, path):
        if self.command == "GET":
            return self.send({"received": len(S["hooks"]), "last": S["hooks"][-20:]})
        S["hooks"] = S["hooks"][-400:] + [{"path": path, "at": now(), "event": self.data.get("event") or self.data.get("type"), "headers": {k: v for k, v in self.headers.items() if k.lower().startswith("x-")}, "bytes": len(self.raw)}]
        DIRTY.set()
        if path.startswith("/broken"):
            return self.send({"error": "our database is down"}, 500)
        return self.send({"ok": True})


if __name__ == "__main__":
    threading.Thread(target=saver, daemon=True).start()
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.request_queue_size = 128
    ThreadingHTTPServer(("0.0.0.0", 80), Handler).serve_forever()
