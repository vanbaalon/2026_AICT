"""A minimal Telegram Bot API client using only the standard library."""
import json, mimetypes, os, ssl, uuid, urllib.error, urllib.request

API = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(RuntimeError):
    pass


class Bot:
    def __init__(self, token):
        if not token or ":" not in token:
            raise TelegramError("no valid bot token (get one from @BotFather; see README)")
        self.token = token
        self.ctx = ssl.create_default_context()

    def call(self, method, http_timeout=30, **params):
        params = {k: v for k, v in params.items() if v is not None}
        data = json.dumps(params).encode("utf-8")
        req = urllib.request.Request(API.format(token=self.token, method=method), data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=http_timeout, context=self.ctx) as r:
                out = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                out = json.loads(e.read().decode("utf-8"))
            except Exception:
                raise TelegramError(f"{method}: HTTP {e.code}") from None
        if not out.get("ok"):
            raise TelegramError(f"{method}: {out.get('description', out)}")
        return out["result"]

    def me(self):
        return self.call("getMe")

    def updates(self, offset=None, timeout=20):
        return self.call("getUpdates", http_timeout=timeout + 15, offset=offset, timeout=timeout,
                         allowed_updates=["message", "edited_message", "channel_post", "callback_query",
                                          "my_chat_member", "message_reaction", "poll"])

    def send(self, chat_id, text, reply_to=None, buttons=None, thread=None, more_rows=None):
        """buttons: (label, callback_data) pairs on one row; more_rows: further rows of such pairs; thread: forum topic id."""
        rows = ([buttons] if buttons else []) + list(more_rows or [])
        return self.call("sendMessage", chat_id=chat_id, text=text[:4096], message_thread_id=thread,
                         reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True} if reply_to else None,
                         reply_markup={"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in r] for r in rows]} if rows else None,
                         link_preview_options={"is_disabled": True})

    def send_rich(self, chat_id, markdown, reply_to=None, thread=None):
        """A rich message (Bot API 10.1+): Markdown with $...$ / $$...$$ rendered as formulas, up to 32768 characters."""
        return self.call("sendRichMessage", chat_id=chat_id, message_thread_id=thread,
                         rich_message={"markdown": markdown[:32000]},
                         reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True} if reply_to else None)

    def upload(self, method, field, path, http_timeout=300, **params):
        """multipart/form-data upload of one file (sendDocument etc.)."""
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in params.items():
            if v is None:
                continue
            v = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        name = os.path.basename(path)
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        with open(path, "rb") as f:
            data = f.read()
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                     f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b"\r\n")
        body = b"".join(parts) + f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(API.format(token=self.token, method=method), data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=http_timeout, context=self.ctx) as r:
                out = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            out = json.loads(e.read().decode("utf-8") or "{}")
        if not out.get("ok"):
            raise TelegramError(f"{method}: {out.get('description', out)}")
        return out["result"]

    def send_file(self, chat_id, path, caption=None, reply_to=None, thread=None):
        return self.upload("sendDocument", "document", path, chat_id=chat_id, caption=(caption or "")[:1000] or None,
                           message_thread_id=thread,
                           reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True} if reply_to else None)

    def download(self, file_id, dest):
        """Download a file someone posted (the Bot API allows files up to 20 MB)."""
        info = self.call("getFile", file_id=file_id)
        url = f"https://api.telegram.org/file/bot{self.token}/{info['file_path']}"
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with urllib.request.urlopen(url, timeout=300, context=self.ctx) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
        return dest

    def answer(self, callback_id, text=""):
        return self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)

    def edit(self, chat_id, message_id, text):
        return self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text[:4096])

    def leave(self, chat_id):
        return self.call("leaveChat", chat_id=chat_id)
