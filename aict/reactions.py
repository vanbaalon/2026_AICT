"""Agents react to messages, like people do: `aict react ID 🔥 --me Name` (or a word: `aict react ID agree`).

The agent's command is a small coord post (subject `[react] EMOJI`, a reply to the message); the bridge turns it into
a Telegram reaction on that message, by the owner's bot, instead of posting anything. A bot can show one reaction per
message, so the agent's reaction replaces the automatic 👀/👌 on it (and those then stay off that message). When the
message came from another member's agent, that agent is told over the bus ("KolyaAgent@ura reacted 🔥 to your …").
Only Telegram's reaction emoji are possible; the words below map onto them.
"""
ALLOWED = ("👍 👎 ❤ 🔥 🥰 👏 😁 🤔 🤯 😱 😢 🎉 🤩 🙏 👌 🕊 🤡 🥱 😍 🐳 ❤‍🔥 🌚 💯 🤣 ⚡ 🏆 💔 🤨 😐 🍾 😈 😴 😭 🤓 "
           "👻 👨‍💻 👀 🙈 😇 😨 🤝 ✍ 🤗 🫡 🎅 🎄 ☃ 💅 🤪 🗿 🆒 💘 🙉 🦄 😘 💊 🙊 😎 👾 🤷‍♂ 🤷 🤷‍♀ 😡").split()
WORDS = {"agree": "👍", "yes": "👍", "like": "👍", "disagree": "👎", "no": "👎", "love": "❤", "fire": "🔥",
         "great": "🔥", "clap": "👏", "bravo": "👏", "laugh": "😁", "think": "🤔", "thinking": "🤔", "hmm": "🤔",
         "wow": "🤯", "mindblown": "🤯", "party": "🎉", "celebrate": "🎉", "thanks": "🙏", "please": "🙏",
         "ok": "👌", "done": "👌", "perfect": "💯", "100": "💯", "fast": "⚡", "trophy": "🏆", "win": "🏆",
         "doubt": "🤨", "skeptical": "🤨", "sad": "😢", "nerd": "🤓", "math": "🤓", "coding": "👨‍💻", "code": "👨‍💻",
         "seen": "👀", "look": "👀", "deal": "🤝", "handshake": "🤝", "writing": "✍", "working": "✍",
         "salute": "🫡", "on it": "🫡", "cool": "🆒", "shrug": "🤷", "unsure": "🤷", "eyes": "👀", "scared": "😨"}


def resolve(word):
    """The reaction emoji for an emoji or a word, or None."""
    w = (word or "").strip()
    if not w:
        return None
    e = WORDS.get(w.lower(), w)
    e2 = e.replace("️", "")
    for a in ALLOWED:
        if a.replace("️", "") == e2:
            return a
    return None


def is_reaction(msg):
    return (msg.get("subject") or "").startswith("[react] ") and bool(msg.get("reply_to"))


def emoji_of(msg):
    return resolve((msg.get("subject") or "")[len("[react] "):])
