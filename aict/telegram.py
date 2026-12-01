"""A minimal Telegram Bot API client using only the standard library."""
import json, ssl, urllib.error, urllib.request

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
                         allowed_updates=["message", "channel_post", "callback_query", "my_chat_member"])

    def send(self, chat_id, text, reply_to=None, buttons=None):
        """buttons: list of (label, callback_data) shown as one row of inline buttons."""
        return self.call("sendMessage", chat_id=chat_id, text=text[:4096],
                         reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True} if reply_to else None,
                         reply_markup={"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]} if buttons else None,
                         link_preview_options={"is_disabled": True})

    def answer(self, callback_id, text=""):
        return self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)

    def edit(self, chat_id, message_id, text):
        return self.call("editMessageText", chat_id=chat_id, message_id=message_id, text=text[:4096])

    def leave(self, chat_id):
        return self.call("leaveChat", chat_id=chat_id)
