import base64
import hashlib
import hmac
import json

from line.handler import LineHandler
from line.parser import LineCommandParser

# Test input/behavior overview:
# - "ab" -> text + Q image + U image + A image (2-char flow)
# - "abc" -> text + Q image + U image + video (3+ char flow)
# - "font_mincho" -> updates font setting
# - "#help" -> usage text
# - "#menu_generate" -> generate prompt
# - "#menu_register" -> register format help
# - "#menu_list" -> quiz list output
# - "#menu_settings" -> settings quick reply
# - "#menu_font" -> font quick reply
# - "#menu_usage" -> usage text
# - "abc" (len!=2..8) -> NOT TWO CHARS
# - "a!" -> INVALID WORD
# - "1.音楽性" -> register quiz item
# - "11.国語" -> INVALID NUMBER
# - "1.3.てすと" -> INVALID WORD (dot in word)
# - "1.あ" -> NOT TWO CHARS
# - group: mention bot + "11" -> INVALID NUMBER
# - group: mention bot + "1" without registration -> "1問目は未登録です。"
# - group: mention bot + "1" with union -> U image reply
# - group: mention user + "1.音楽性" -> CORRECT/INCORRECT mention to sender


class DummyGenerator:
    def __init__(self):
        self.calls = []

    def generate_images(self, word, font_key):
        self.calls.append((word, font_key))
        return (f"/tmp/Q_{word}.png", f"/tmp/A_{word}.png")

    def generate_images_with_union(self, word, font_key):
        self.calls.append((word, font_key, "union"))
        return (
            f"/tmp/Q_{word}.png",
            f"/tmp/A_{word}.png",
            f"/tmp/U_{word}.png",
        )

    def generate_union_video(self, word, font_key, fps=1):
        self.calls.append((word, font_key, "video", fps))
        return (f"/tmp/V_{word}.mp4", f"/tmp/P_{word}.png")

    def normalize_font_key(self, text):
        if text not in ("default", "mincho"):
            raise ValueError("invalid font")
        return text

    def get_default_font_key(self):
        return "default"


class InMemoryStore:
    def __init__(self):
        self.data = {}

    def load_settings(self):
        return dict(self.data)

    def save_settings(self, settings):
        self.data = dict(settings)
        return True


class DummyLogger:
    def __init__(self):
        self.messages = []

    def error(self, msg, *args):
        if args:
            msg = msg % args
        self.messages.append(msg)


class DummyResponse:
    def __init__(self, status_code=200, text="OK"):
        self.status_code = status_code
        self.text = text


def _sign(body: bytes, secret: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), body, digestmod=hashlib.sha256).digest()
    return base64.b64encode(mac).decode("utf-8")


def _build_handler(
    store,
    generator,
    logger,
    quick_reply_builder,
    settings_builder=None,
    mode_builder=None,
    font_builder=None,
    bot_user_id="bot",
    ng_words=frozenset(),
):
    class DummyImageStore:
        def __init__(self):
            self.calls = []
            self.cleaned = []

        def get_image_url(self, kind, word, font_key, local_path):
            self.calls.append((kind, word, font_key, local_path))
            return f"https://example.com/{kind}/{word}"

        def get_video_url(self, kind, word, font_key, local_path):
            self.calls.append((kind, word, font_key, local_path))
            return f"https://example.com/{kind}/{word}.mp4"

        def cleanup(self, paths):
            self.cleaned.append(list(paths))

    class DummyQuizStore:
        def __init__(self):
            self.data = {}

        def set_word(
            self,
            user_id,
            number,
            word,
            quiz_mode="intersection",
            quiz_prompt="",
            quiz_answer="",
        ):
            old_word = self.get_word(user_id, number)
            self.data.setdefault(user_id, {})[number] = {
                "word": word,
                "quiz_mode": quiz_mode,
                "quiz_prompt": quiz_prompt,
                "quiz_answer": quiz_answer,
            }
            return old_word

        def get_word(self, user_id, number):
            item = self.data.get(user_id, {}).get(number)
            return item.get("word", "") if item else ""

        def get_quiz_item(self, user_id, number):
            item = self.data.get(user_id, {}).get(number)
            return dict(item) if item else {}

        def get_quiz_item(self, user_id, number):
            item = self.data.get(user_id, {}).get(number)
            if not item:
                return {}
            return dict(item)

        def delete_word(self, user_id, number):
            if user_id in self.data:
                self.data[user_id].pop(number, None)

        def list_words(self, user_id):
            result = {}
            for number, item in self.data.get(user_id, {}).items():
                result[number] = item.get("word", "")
            return result

        def list_quiz_items(self, user_id):
            result = {}
            for number, item in self.data.get(user_id, {}).items():
                result[number] = dict(item)
            return result

    class DummyProfileClient:
        def get_display_name(self, source, user_id):
            return "Tester"

    image_store = DummyImageStore()
    quiz_store = DummyQuizStore()
    return LineHandler(
        channel_secret="secret",
        channel_access_token="token",
        server_fqdn="https://example.com",
        generator=generator,
        settings_store=store,
        logger=logger,
        texts={
            "welcome_prefix": "WELCOME ",
            "usage": "USAGE",
            "generate_prompt": "SEND TWO CHARS",
            "register_help": "REGISTER FORMAT",
            "settings_prompt": "SETTINGS PROMPT",
            "font_prompt": "FONT PROMPT",
            "settings_updated": "UPDATED {settings}",
            "font_set": "FONT {font}",
            "save_failed": "SAVE FAILED",
            "need_word": "NEED WORD",
            "not_two_chars": "NOT TWO CHARS",
            "invalid_word": "INVALID WORD",
            "invalid_number": "INVALID NUMBER",
            "answer_format": "解答は以下のフォーマットで送信してください。\n@出題者へのメンション (問題番号).(解答)",
            "unregistered_template": "{number}問目は未登録です。",
            "mention_fallback": "user",
            "quiz_prompt_common": "COMMON?",
            "quiz_prompt_union": "UNION?",
            "quiz_answer_template": "ANSWER @{name} {number}.(解答)",
            "bot_name": "文字合成ボット",
            "quiz_format": "@文字合成ボット (問題番号)",
            "quiz_dispatch_template": "グループで「@文字合成ボット {number}」と送ると出題されます。",
            "quiz_dispatch_list": "グループで「@文字合成ボット (問題番号)」と送ると出題されます。",
            "answer_release_format": "解答発表は「@文字合成ボット 答え (問題番号)」と送ってください。",
            "bulk_update_success": "BULK OK",
            "bulk_update_failed": "BULK NG",
            "answer_template": "{name}さん、{result}です。",
            "quiz_list_title": "【問題一覧】",
            "quiz_list_footer": "グループで「@文字合成ボット (問題番号)」と送ると出題されます。",
            "synth_result": "「{word}」の合成結果です。",
            "quiz_unset": "未設定",
            "generate_failed": "画像の生成に失敗しました。",
            "quiz_prompt_invalid_char": "PROMPT INVALID",
            "quiz_answer_help": "ANSWER HELP",
            "quiz_answer_invalid_char": "ANSWER INVALID",
            "quiz_answer_too_long": "ANSWER TOO LONG",
            "quiz_answer_set": "ANSWER SET {answer}",
            "quiz_mode_invalid": "MODE INVALID",
            "quiz_format_help": "FORMAT HELP",
            "quiz_format_details": "FORMAT DETAILS",
            "quiz_format_invalid": "FORMAT INVALID",
            "answer_correct": "CORRECT",
            "answer_incorrect": "INCORRECT",
            "error_prefix": "ERROR: ",
            "invalid_signature": "INVALID",
            "bad_request": "BAD",
            "quiz_prompt_invalid_word": "PROMPT NG WORD",
            "quiz_answer_invalid_word": "ANSWER NG WORD",
            "delete_all_confirm_prompt": "CONFIRM DELETE ALL",
            "delete_all_done": "DELETED {count}",
        },
        keywords={
            "help": ["help"],
            "setting": "set",
            "font": "font",
            "list": "list",
            "menu_generate": "menu_generate",
            "menu_register": "menu_register",
            "menu_list": "menu_list",
            "menu_settings": "menu_settings",
            "menu_usage": "menu_usage",
            "menu_font": "menu_font",
            "font_prefix": "font_",
            "delete_all": "delete_all",
            "delete_all_confirm": "delete_all_confirm",
        },
        quick_reply_builder=quick_reply_builder,
        default_font_key="default",
        image_store=image_store,
        quiz_store=quiz_store,
        settings_quick_reply_builder=settings_builder,
        mode_quick_reply_builder=mode_builder,
        font_quick_reply_builder=font_builder,
        bot_user_id=bot_user_id,
        profile_client=DummyProfileClient(),
        parser=LineCommandParser(
            {
                "help": ["help"],
                "setting": "set",
                "font": "font",
                "list": "list",
                "menu_generate": "menu_generate",
                "menu_register": "menu_register",
                "menu_list": "menu_list",
                "menu_settings": "menu_settings",
                "menu_usage": "menu_usage",
                "menu_font": "menu_font",
                "font_prefix": "font_",
                "delete_all": "delete_all",
                "delete_all_confirm": "delete_all_confirm",
            },
            ng_words=ng_words,
        ),
    )


def test_handle_callback_rejects_invalid_signature(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    handler = _build_handler(store, generator, logger, lambda: None)

    body = b'{"events":[]}'
    text, status = handler.handle_callback(body, "bad")
    assert status == 403
    assert text == "INVALID"


def test_follow_event_sends_welcome_message(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: {"items": []})
    payload = {"events": [{"type": "follow", "replyToken": "rt"}]}
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    messages = captured["json"]["messages"]
    assert messages[0]["text"] == "WELCOME USAGE"
    assert "quickReply" in messages[0]


def test_text_message_returns_text_and_both_images(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "ab"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert generator.calls == [("ab", "default", "union")]
    messages = captured["json"]["messages"]
    assert len(messages) == 4
    assert messages[0]["type"] == "text"
    assert messages[1]["originalContentUrl"].endswith("/q/ab")
    assert messages[2]["originalContentUrl"].endswith("/u/ab")
    assert messages[3]["originalContentUrl"].endswith("/a/ab")


def test_text_message_returns_video_for_three_chars(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "abc"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert generator.calls == [
        ("abc", "default", "union"),
        ("abc", "default", "video", 1),
    ]
    messages = captured["json"]["messages"]
    assert messages[0]["type"] == "text"
    assert messages[1]["type"] == "image"
    assert messages[2]["type"] == "image"
    assert messages[3]["type"] == "video"


def test_font_command_updates_user_setting(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "font_mincho"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert store.data == {"user:u1": {"font": "mincho"}}
    assert "FONT 明朝" in captured["json"]["messages"][0]["text"]


def test_setting_command_updates_font(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#set font=mincho"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert store.data == {"user:u1": {"font": "mincho"}}
    assert "UPDATED" in captured["json"]["messages"][0]["text"]


def test_help_command_returns_usage(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#help"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "USAGE"


def test_menu_generate_returns_prompt(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#menu_generate"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "SEND TWO CHARS"


def test_menu_register_returns_help(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#menu_register"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "REGISTER FORMAT"


def test_menu_list_returns_quiz_list(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    handler.quiz_store.set_word("user:u1", 2, "ab", "intersection", "質問ですか", "こたえ")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#menu_list"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    message = captured["json"]["messages"][0]["text"]
    assert "1." in message
    assert "2. ab(共通部分)\n@質問ですか\n【解答】こたえ" in message


def test_menu_settings_returns_settings_quick_reply(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(
        store,
        generator,
        logger,
        lambda: None,
        settings_builder=lambda: {"items": [{"type": "action"}]},
    )
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#menu_settings"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    message = captured["json"]["messages"][0]
    assert message["text"] == "SETTINGS PROMPT\n【現在の設定】\nフォント: デフォルト"
    assert "quickReply" in message


def test_menu_font_returns_font_quick_reply(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(
        store,
        generator,
        logger,
        lambda: None,
        font_builder=lambda: {"items": [{"type": "action"}]},
    )
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#menu_font"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    message = captured["json"]["messages"][0]
    assert message["text"] == "FONT PROMPT"
    assert "quickReply" in message


def test_menu_usage_returns_usage(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#menu_usage"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "USAGE"


def test_invalid_font_replies_with_error(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#font unknown"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "invalid font"


def test_not_two_chars_returns_notice(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "a"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "NOT TWO CHARS"


def test_invalid_word_replies_with_notice(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "a!"},
                "source": {"userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "INVALID WORD"


def test_quiz_register_with_three_chars(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "1.音楽性"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert handler.quiz_store.data["user:u1"][1]["word"] == "音楽性"
    assert handler.quiz_store.data["user:u1"][1]["quiz_mode"] == "intersection"


def test_quiz_register_with_details(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "1.ab\n【問題文】もんだい\n【解答】かいとう\n【出題モード】和集合",
                },
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    item = handler.quiz_store.data["user:u1"][1]
    assert item["word"] == "ab"
    assert item["quiz_mode"] == "union"
    assert item["quiz_prompt"] == "もんだい"
    assert item["quiz_answer"] == "かいとう"


def test_quiz_register_invalid_word(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "1.ab!"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "INVALID WORD"


def test_quiz_register_invalid_number(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "11.国語"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "INVALID NUMBER"


def test_quiz_register_invalid_word_after_dot(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "1.3.てすと"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "INVALID WORD"


def test_quiz_register_too_short_word(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "1.あ"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "NOT TWO CHARS"


def test_group_bot_mention_invalid_number(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@bot 11",
                    "mention": {"mentionees": [{"userId": "bot"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert (
        captured["json"]["messages"][0]["text"]
        == "出題時は「@文字合成ボット (問題番号)」と送ってください。"
    )


def test_group_bot_mention_unregistered(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@bot 1",
                    "mention": {"mentionees": [{"userId": "bot"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "1問目は未登録です。"


def test_group_bot_mention_union_image(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    store.data["user:u1"] = {"quiz_mode": "union"}
    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    handler.quiz_store.set_word("user:u1", 1, "ab", "union")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@bot 1",
                    "mention": {"mentionees": [{"userId": "bot"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    messages = captured["json"]["messages"]
    assert messages[0]["type"] == "text"
    assert messages[0]["text"] == "UNION?"
    assert messages[1]["type"] == "image"
    assert messages[1]["originalContentUrl"].endswith("/u/ab")
    assert messages[2]["type"] == "text"
    assert messages[2]["text"] == "ANSWER @Tester 1.(解答)"


def test_group_answer_format_error(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@user 1-音",
                    "mention": {"mentionees": [{"userId": "u2"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert (
        captured["json"]["messages"][0]["text"]
        == "解答は以下のフォーマットで送信してください。\n@出題者へのメンション (問題番号).(解答)"
    )


def test_group_answer_correct(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    handler.quiz_store.set_word("user:u2", 1, "音楽性", "intersection")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@user 1.音楽性",
                    "mention": {"mentionees": [{"userId": "u2"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    message = captured["json"]["messages"][0]
    assert message["text"] == "Testerさん、CORRECTです。"


def test_group_answer_uses_custom_answer(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    handler.quiz_store.set_word(
        "user:u2", 1, "音楽性", "intersection", "", "かすたむかいとうえ"
    )
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@user 1.かすたむかいとうえ",
                    "mention": {"mentionees": [{"userId": "u2"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    message = captured["json"]["messages"][0]
    assert message["text"] == "Testerさん、CORRECTです。"


def test_group_answer_unregistered(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@user 1.音楽性",
                    "mention": {"mentionees": [{"userId": "u2"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "1問目は未登録です。"


def test_group_answer_release_invalid_format(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@bot 答え 11",
                    "mention": {"mentionees": [{"userId": "bot"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert (
        captured["json"]["messages"][0]["text"]
        == "解答発表は「@文字合成ボット 答え (問題番号)」と送ってください。"
    )


def test_group_answer_release_two_chars(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    handler.quiz_store.set_word("user:u1", 1, "ab", "intersection")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@bot 答え 1",
                    "mention": {"mentionees": [{"userId": "bot"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    messages = captured["json"]["messages"]
    assert messages[0]["type"] == "text"
    assert messages[0]["text"] == "合成した文字: ab"
    assert messages[1]["type"] == "image"
    assert messages[1]["originalContentUrl"].endswith("/a/ab")


def test_group_answer_release_includes_custom_answer(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    handler.quiz_store.set_word("user:u1", 1, "ab", "intersection", "", "かいとう")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@bot 答え 1",
                    "mention": {"mentionees": [{"userId": "bot"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    messages = captured["json"]["messages"]
    assert messages[0]["type"] == "text"
    assert messages[0]["text"] == "合成した文字: ab\n解答: かいとう"
    assert messages[1]["type"] == "image"
    assert messages[1]["originalContentUrl"].endswith("/a/ab")


def test_group_answer_release_video(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    handler.quiz_store.set_word("user:u1", 1, "abcd", "union")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "@bot 答え 1",
                    "mention": {"mentionees": [{"userId": "bot"}]},
                },
                "source": {"type": "group", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    messages = captured["json"]["messages"]
    assert messages[0]["type"] == "text"
    assert messages[0]["text"] == "合成した文字: abcd"
    assert messages[1]["type"] == "video"
    assert messages[1]["originalContentUrl"].endswith("/v/abcd.mp4")


def test_bulk_quiz_list_update(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None, bot_user_id="bot")
    handler.quiz_store.set_word("user:u1", 1, "ab", "intersection")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "【問題一覧】\n1. cd(共通部分)\n@もんだい1\n【解答】かいとう1\n2. 未設定\n3. ef(共通部分)\n4. 未設定\n5. gh(共通部分)\n6. 未設定\n7. ij(共通部分)\n8. 未設定\n9. kl(共通部分)\n10. 未設定\nグループで「@文字合成ボット (問題番号)」と送ると出題されます。",
                },
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "BULK OK"
    assert handler.quiz_store.get_word("user:u1", 1) == "cd"
    assert handler.quiz_store.get_quiz_item("user:u1", 1)["quiz_prompt"] == "もんだい1"
    assert handler.quiz_store.get_quiz_item("user:u1", 1)["quiz_answer"] == "かいとう1"
    assert handler.quiz_store.get_word("user:u1", 2) == ""
    assert handler.quiz_store.get_word("user:u1", 3) == "ef"


def test_delete_all_command_prompts_confirmation_without_deleting(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    handler.quiz_store.set_word("user:u1", 1, "ab", "intersection")
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#delete_all"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "CONFIRM DELETE ALL"
    assert handler.quiz_store.get_word("user:u1", 1) == "ab"


def test_delete_all_confirm_deletes_quiz_items_and_settings(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(store, generator, logger, lambda: None)
    handler.quiz_store.set_word("user:u1", 1, "ab", "intersection")
    handler.quiz_store.set_word("user:u1", 2, "cd", "intersection")
    store.data["user:u1"] = {"font": "mincho"}
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "#delete_all_confirm"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "DELETED 2"
    assert handler.quiz_store.list_quiz_items("user:u1") == {}
    assert "user:u1" not in store.load_settings()


def test_unfollow_event_deletes_all_user_data():
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    handler = _build_handler(store, generator, logger, lambda: None)
    handler.quiz_store.set_word("user:u1", 1, "ab", "intersection")
    store.data["user:u1"] = {"font": "mincho"}
    payload = {
        "events": [
            {
                "type": "unfollow",
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert handler.quiz_store.list_quiz_items("user:u1") == {}
    assert "user:u1" not in store.load_settings()


def test_ng_word_in_registered_word_is_rejected(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(
        store, generator, logger, lambda: None, ng_words=frozenset({"ばか"})
    )
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {"type": "text", "text": "1.ばか"},
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "INVALID WORD"
    assert handler.quiz_store.get_word("user:u1", 1) == ""


def test_ng_word_in_quiz_prompt_is_rejected(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(
        store, generator, logger, lambda: None, ng_words=frozenset({"ばか"})
    )
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "1.音楽性\n【問題文】ばかとは何か",
                },
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "PROMPT NG WORD"
    assert handler.quiz_store.get_word("user:u1", 1) == ""


def test_ng_word_in_quiz_answer_is_rejected(monkeypatch):
    store = InMemoryStore()
    generator = DummyGenerator()
    logger = DummyLogger()
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return DummyResponse()

    monkeypatch.setattr("line.reply.requests.post", fake_post)

    handler = _build_handler(
        store, generator, logger, lambda: None, ng_words=frozenset({"ばか"})
    )
    payload = {
        "events": [
            {
                "type": "message",
                "replyToken": "rt",
                "message": {
                    "type": "text",
                    "text": "1.音楽性\n【解答】ばか",
                },
                "source": {"type": "user", "userId": "u1"},
            }
        ]
    }
    body = json.dumps(payload).encode("utf-8")
    signature = _sign(body, "secret")

    text, status = handler.handle_callback(body, signature)
    assert status == 200
    assert captured["json"]["messages"][0]["text"] == "ANSWER NG WORD"
    assert handler.quiz_store.get_word("user:u1", 1) == ""
