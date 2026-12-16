"""Run a fresh enrollment through the real launcher using only loopback test servers.

Run scripts/start --test once first. The optional --voice variant requires the
speech assets and uses real CPU inference. No bot credentials or GPU are used.
"""

import argparse
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def update(number, command, user, chat):
    return {
        "update_id": number,
        "message": {
            "message_id": number,
            "chat": {"id": chat, "type": "private" if chat > 0 else "supergroup"},
            "from": {"id": user, "is_bot": False},
            "text": command,
        },
    }


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, body):
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            # The client closes an outstanding long poll during normal shutdown.
            if not self.path.endswith("/getUpdates"):
                raise

    def do_GET(self):
        if self.path == "/v1/models":
            self.respond({"data": [{"id": "generic-demo"}]})
        else:
            self.send_error(404)

    def do_POST(self):
        method = self.path.split("/")[-1]
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if method == "sendVoice":
            assert b"OggS" in raw and b"audio/ogg" in raw
            self.server.events.put(("voice", True))
            return self.respond({"ok": True, "result": {"message_id": 99}})
        body = json.loads(raw)
        result = True
        if method == "completions":
            self.server.events.put(("prompt", body))
            answer = "**Synthetic reply**\n\n" + "ordered words " * 300 + "\n\nEND"
            return self.respond({"choices": [{"message": {"role": "assistant", "content": answer}}]})
        if method == "getMe":
            result = {"username": "DemoBot", "id": 55, "can_join_groups": True}
        elif method == "getUpdates":
            try:
                result = self.server.updates.get(timeout=0.2)
            except queue.Empty:
                result = []
        elif method == "setMyCommands":
            self.server.events.put(("menu", body))
        elif method in ("sendMessage", "editMessageText"):
            self.server.events.put(("reply", body))
            result = {"message_id": 42}
        elif method != "deleteMyCommands":
            self.server.events.put(("unexpected", method))
        self.respond({"ok": True, "result": result})


def exercise(server, home, voice):
    base = f"http://127.0.0.1:{server.server_port}"
    config = home / "config.toml"
    config.write_text(f'api_base = "{base}"\ndetect_gpu = false\ncomfy_endpoints = []\n')
    token = home / "token"
    token.write_text("mock")
    env = dict(
        os.environ,
        HOME=str(home),
        TG_CODE_DIR=str(home),
        TG_TOKEN_FILE=str(token),
        NO_PROXY="127.0.0.1",
        no_proxy="127.0.0.1",
        PIP_NO_INDEX="1",
    )
    cmd = [ROOT / "scripts/start", "--shared", "--endpoint", base + "/v1"]
    if voice:
        assert "TG_SPEECH_DIR" in env, "Set TG_SPEECH_DIR to a verified speech installation"
        cmd.append("--voice")
    with subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, text=True) as bot:

        def console():
            for line in bot.stdout:
                if line.startswith("/start "):
                    server.updates.put([update(1, line.strip(), 7, 7)])
                elif line.startswith("/bind@"):
                    server.updates.put([update(2, line.strip(), 7, -10)])

        threading.Thread(target=console, daemon=True).start()
        deadline = time.monotonic() + (90 if voice else 35)
        replies, prompts, spoken = [], [], False
        try:
            while time.monotonic() < deadline:
                assert bot.poll() is None, f"Frontend exited with {bot.returncode}"
                try:
                    kind, data = server.events.get(timeout=0.3)
                except queue.Empty:
                    continue
                if kind == "menu":
                    assert data["scope"]["chat_id"] == -10
                    commands = {item["command"] for item in data["commands"]}
                    assert ("voice" in commands) == voice and "tools" not in commands
                    question = "/voice synthetic" if voice else "/ask synthetic"
                    server.updates.put([update(3, "/ask rejected", 8, -11), update(4, question, 9, -10)])
                elif kind == "prompt":
                    prompts.append(data["messages"][-1]["content"])
                    assert "tools" not in data
                elif kind == "reply":
                    assert data["chat_id"] == -10
                    if data["text"].startswith("<b>Part "):
                        replies.append(data["text"])
                elif kind == "voice":
                    spoken = True
                else:
                    raise AssertionError(kind)
                if len(replies) == 2 and spoken == voice:
                    break
            assert prompts == ["synthetic"], prompts
            assert len(replies) == 2 and "Part 1/2" in replies[0] and "Part 2/2" in replies[1]
            assert replies[-1].endswith("END") and sum(t.count("ordered") for t in replies) == 300
            assert spoken == voice
            saved = tomllib.loads(config.read_text())
            assert saved["shared_group_id"] == saved["group_id"] == -10 and not saved["bind_hash"]
            assert "synthetic" not in config.read_text()
            print("Passed pairing, group gate, discovery, chat and ordered delivery. Voice enabled =", voice)
        finally:
            bot.terminate()
            bot.wait(timeout=10)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--voice", action="store_true")
    args = ap.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server, tempfile.TemporaryDirectory() as home:
        server.events = queue.Queue()
        server.updates = queue.Queue()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            exercise(server, Path(home), args.voice)
        finally:
            server.shutdown()


if __name__ == "__main__":
    main()
