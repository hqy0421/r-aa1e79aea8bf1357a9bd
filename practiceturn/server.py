"""Local HTTP entry point for the rehearsal desk."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.parse import urlsplit

from .adapter import LocalAdapter
from .replay import cue_audio, find_event, review
from .redraft import build_redraft_room, plan_redraft
from .script import Script
from .session import Conflict, Rehearsal
from .store import Store
from .persistence.production import ProductionStore
from .review.production import ProductionAPI


PACKAGE = Path(__file__).parent
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/redraft.js": ("redraft.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/production.js": ("production.js", "text/javascript"),
    "/stage.js": ("stage.js", "text/javascript"),
    "/props.js": ("props.js", "text/javascript"),
    "/calls.js": ("calls.js", "text/javascript"),
    "/reading.js": ("reading.js", "text/javascript"),
    "/loadin.js": ("loadin.js", "text/javascript"),
    "/camera.js": ("camera.js", "text/javascript"),
    "/production.css": ("production.css", "text/css"),
}
RECORDING_TYPES = {"audio/webm", "audio/ogg", "audio/mp4", "audio/wav"}
MAX_AUDIO = 2_000_000


def make_server(host, port, db_path, script_path=None, adapter=None):
    script = Script(Path(script_path) if script_path else PACKAGE / "data" / "show.json")
    rehearsal = Rehearsal(script, adapter if adapter is not None else LocalAdapter())
    store = Store(db_path)
    production = ProductionAPI(ProductionStore(store), script)

    class Handler(BaseHTTPRequestHandler):
        def send_bytes(self, status, body, mime):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", len(body))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def send_json(self, status, data):
            self.send_bytes(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8")

        def read_body(self, limit):
            count = int(self.headers.get("Content-Length", 0))
            if not 0 < count <= limit:
                raise ValueError("请求为空或体积超限。")
            return self.rfile.read(count)

        def read_json(self, limit=32_768):
            if self.headers.get_content_type() != "application/json":
                raise ValueError("需要 JSON 请求。")
            payload = json.loads(self.read_body(limit))
            if not isinstance(payload, dict):
                raise ValueError("需要 JSON 对象。")
            return payload

        def redraft_script_doc(self, data):
            """Accept the new draft as an object, JSON text, or a local path."""
            documents = []
            for key in ("script", "new_script", "draft", "script_doc"):
                value = data.get(key)
                if isinstance(value, dict):
                    documents.append(value)
                elif isinstance(value, str) and value.strip():
                    documents.append(json.loads(value))
            for key in ("script_text", "draft_text"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    documents.append(json.loads(value))
            script_path = data.get("script_path")
            if isinstance(script_path, str) and script_path.strip():
                documents.append(json.loads(Path(script_path).read_text(encoding="utf-8")))
            if not documents:
                raise ValueError("请提供新稿：script 为剧本 JSON 对象，或 script_text 为 JSON 文本。")
            document = documents[0]
            if not isinstance(document, dict):
                raise ValueError("新稿必须是剧本 JSON 对象。")
            return document

        @staticmethod
        def redraft_selectors(data, source_id=None):
            take = data.get("take_number", data.get("source_take", data.get("take")))
            if isinstance(take, str) and take.strip().isdigit():
                take = int(take)
            return {
                "source_room_id": source_id or data.get("source_room_id") or data.get("room_id"),
                "event_id": data.get("event_id") or data.get("source_event_id"),
                "line_id": data.get("line_id") or data.get("source_line_id"),
                "take_number": take,
                "target_line_id": data.get("target_line_id"),
            }

        def redraft_plan(self, data, source_id=None):
            selector = self.redraft_selectors(data, source_id)
            if not selector["source_room_id"]:
                raise ValueError("请选择要接续的旧排练。")
            source = store.get(selector["source_room_id"])
            document = self.redraft_script_doc(data)
            return plan_redraft(
                source, document,
                old_script=rehearsal.script_for(source),
                event_id=selector["event_id"], line_id=selector["line_id"],
                take_number=selector["take_number"],
                target_line_id=selector["target_line_id"],
            )

        def redraft_create(self, data, source_id=None):
            plan = self.redraft_plan(data, source_id)
            if plan["status"] in ("ambiguous", "unmatched"):
                if plan["status"] == "ambiguous":
                    message = "新稿中有两句相同台词，无法明确对应原交棒；请在候选中指定 target_line_id 后再另存。"
                else:
                    message = "新稿中找不到与旧交棒明确对应的台词。"
                error = Conflict(message)
                error.details = {"plan": plan, "code": plan["status"]}
                raise error
            selector = self.redraft_selectors(data, source_id)
            source = store.get(selector["source_room_id"])
            document = self.redraft_script_doc(data)
            room = build_redraft_room(
                source, plan, document, rehearsal.script_for(source), rehearsal.clock())
            store.add(room)
            view = rehearsal.view(room)
            # Dual shape: the view itself (like POST /api/rooms) plus nested
            # room/plan for callers that prefer an envelope.
            return {**view, "room": view, "plan": plan}

        def run_request(self, callback):
            try:
                callback(urlsplit(self.path).path)
            except Conflict as exc:
                payload = {"error": str(exc)}
                details = getattr(exc, "details", None)
                if isinstance(details, dict):
                    payload.update(details)
                self.send_json(409, payload)
            except KeyError:
                self.send_json(404, {"error": "找不到该排练或录音。"})
            except (ValueError, TypeError) as exc:
                payload = {"error": str(exc)}
                details = getattr(exc, "details", None)
                if isinstance(details, dict):
                    payload.update(details)
                self.send_json(400, payload)

        def do_GET(self):
            self.run_request(self.get_route)

        def do_POST(self):
            self.run_request(self.post_route)

        def get_route(self, path):
            if path in ASSETS:
                filename, mime = ASSETS[path]
                self.send_bytes(200, (PACKAGE / "web" / filename).read_bytes(), mime + "; charset=utf-8")
                return
            if path == "/api/script":
                self.send_json(200, script.public)
                return
            if production.dispatch(self, "GET", path):
                return
            if path.strip("/") == "api/rooms":
                self.send_json(200, {"rooms": store.list_rooms()})
                return
            parts = path.strip("/").split("/")
            if parts[:2] != ["api", "rooms"] or len(parts) < 3:
                raise KeyError(path)
            room_id = parts[2]
            if len(parts) == 3:
                self.send_json(200, rehearsal.view(store.get(room_id)))
            elif len(parts) == 4 and parts[3] == "review":
                room, audio_events = store.review_data(room_id)
                self.send_json(200, review(room, audio_events))
            elif len(parts) == 5 and parts[3] == "audio":
                event = find_event(store.get(room_id), parts[4])
                if event["kind"] == "partner":
                    self.send_bytes(200, cue_audio(event), "audio/wav")
                else:
                    mime, body = store.audio(room_id, parts[4])
                    self.send_bytes(200, body, mime)
            else:
                raise KeyError(path)

        def post_route(self, path):
            if production.dispatch(self, "POST", path):
                return
            parts = path.strip("/").split("/")
            if parts == ["api", "rooms"]:
                data = self.read_json()
                room = rehearsal.start(data.get("scene"), data.get("role"))
                store.add(room)
                self.send_json(201, rehearsal.view(room))
                return
            if parts[:2] in (["api", "redraft"], ["api", "redrafts"]):
                data = self.read_json(128_000)
                if len(parts) == 3 and parts[2] == "plan":
                    self.send_json(200, self.redraft_plan(data))
                elif len(parts) == 2:
                    self.send_json(201, self.redraft_create(data))
                else:
                    raise KeyError(path)
                return
            if (parts[:2] == ["api", "rooms"] and len(parts) in (4, 5)
                    and parts[3] == "redraft"):
                data = self.read_json(128_000)
                source_id = parts[2]
                if len(parts) == 5 and parts[4] == "plan":
                    self.send_json(200, self.redraft_plan(data, source_id))
                elif len(parts) == 4:
                    self.send_json(201, self.redraft_create(data, source_id))
                else:
                    raise KeyError(path)
                return
            if parts[:2] != ["api", "rooms"] or len(parts) not in (4, 5):
                raise KeyError(path)
            room_id, action = parts[2:4]
            if len(parts) == 5:
                if action != "audio":
                    raise KeyError(path)
                mime = self.headers.get_content_type()
                if mime not in RECORDING_TYPES:
                    raise ValueError("录音格式需为 WebM、Ogg、MP4 或 WAV。")
                store.save_audio(room_id, parts[4], mime, self.read_body(MAX_AUDIO))
                self.send_json(200, {"saved": True})
                return
            data = self.read_json()
            if action == "suggest":
                room = store.get(room_id)
                if data.get("revision") != room["revision"]:
                    raise Conflict("排练已发生变化，请刷新当前状态。")
                self.send_json(200, rehearsal.suggest(room, data.get("reading")))
                return
            room, event = store.change(room_id, data.get("revision"),
                                       lambda room: rehearsal.apply(room, action, data))
            self.send_json(200, {"room": rehearsal.view(room), "event": event})

    return ThreadingHTTPServer((host, port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default="var/rehearsals.sqlite")
    args = parser.parse_args()
    with make_server(args.host, args.port, args.db) as server:
        print(f"PracticeTurn: http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
