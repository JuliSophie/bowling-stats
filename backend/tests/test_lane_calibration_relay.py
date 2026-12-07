import unittest

from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

from app.routers.tracking import _validate_browser_lane_message, _validate_companion_lane_message, router


class LaneCalibrationRelayTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(router)
        self.client = self.enterContext(TestClient(app))
        session = self.client.post("/tracking/sessions", json={"playerNames": ["Test"]}).json()
        self.session_id = session["sessionId"]
        self.path = f"/tracking/sessions/{self.session_id}"
        self.lease = {"x-companion-token": session["companionToken"]}

    def envelope(self, kind, request, payload):
        return {"type": kind, "protocolVersion": 1, "sessionId": self.session_id, "requestId": request, "payload": payload}

    def test_private_unseeded_capture_and_apply_use_the_same_browser_and_lease(self):
        with self.assertRaises(WebSocketDisconnect) as rejected:
            with self.client.websocket_connect(f"{self.path}/companion-ws") as anonymous:
                anonymous.receive_json()
        self.assertEqual(4003, rejected.exception.code)
        companion = self.enterContext(self.client.websocket_connect(f"{self.path}/companion-ws", headers=self.lease))
        browser = self.enterContext(self.client.websocket_connect(f"{self.path}/ws"))
        other = self.enterContext(self.client.websocket_connect(f"{self.path}/ws"))
        # Both sockets receive the snapshot and the live-client join events before any private replies.
        for socket, count in [(browser, 3), (other, 2)]:
            for _ in range(count):
                self.assertNotIn("requestId", socket.receive_json())
        capture = self.envelope("lane.screenshot.request", "capture", {})
        browser.send_json(capture)
        self.assertEqual(capture, companion.receive_json())
        other.send_json(capture)
        other.send_json(self.envelope("invalid", "barrier", {}))
        duplicate = other.receive_json()
        self.assertEqual(("lane.error", "capture"), (duplicate["type"], duplicate["requestId"]))
        self.assertEqual("barrier", other.receive_json()["requestId"])
        image = {"mimeType": "image/jpeg", "width": 640, "height": 360, "jpegBase64": "/9j/2Q=="}
        frame = self.envelope("lane.screenshot", "capture", {
            "screenshotId": "frame", "reason": "requested", "capturedAt": "2026-01-01T00:00:00Z", "image": image,
        })
        companion.send_json(frame)
        self.assertEqual(frame, browser.receive_json())
        corners = dict(zip(("topLeft", "topRight", "bottomRight", "bottomLeft"), (
            {"x": .3, "y": .1}, {"x": .7, "y": .1}, {"x": .95, "y": .9}, {"x": .05, "y": .9},
        )))
        apply = self.envelope("lane.quad.apply", "apply", {"screenshotId": "frame", "corners": corners})
        other.send_json(apply)
        self.assertEqual("lane.error", other.receive_json()["type"])
        browser.send_json(apply)
        self.assertEqual(apply, companion.receive_json())
        ack = self.envelope("lane.quad.applied", "apply", {"screenshotId": "frame"})
        companion.send_json(ack)
        self.assertEqual(ack, browser.receive_json())
        refresh_failure = self.envelope("lane.error", "apply", {"message": "Kein neues Bild."})
        companion.send_json(refresh_failure)
        self.assertEqual(refresh_failure, browser.receive_json())
        browser.send_json({**apply, "requestId": "stale"})
        self.assertEqual("lane.error", browser.receive_json()["type"])

    def test_null_corners_are_only_accepted_in_screenshots(self):
        payload = {"screenshotId": "id", "reason": "requested", "capturedAt": "now", "corners": None,
                   "image": {"mimeType": "image/jpeg", "width": 8, "height": 8, "jpegBase64": "/9j/2Q=="}}
        _validate_companion_lane_message(self.envelope("lane.screenshot", "a", payload))
        with self.assertRaises(ValueError):
            _validate_companion_lane_message(self.envelope("lane.screenshot", "a", {**payload, "corners": {}}))
        with self.assertRaises(ValueError):
            _validate_browser_lane_message(self.envelope("lane.quad.apply", "b", {"screenshotId": "id", "corners": None}))

    def test_refresh_supersedes_pending_capture_and_new_lease_cannot_apply_old_frame(self):
        companion = self.enterContext(self.client.websocket_connect(f"{self.path}/companion-ws", headers=self.lease))
        browser = self.enterContext(self.client.websocket_connect(f"{self.path}/ws"))
        browser.receive_json()  # snapshot
        browser.receive_json()  # browser connected
        for request_id in ("first", "refresh"):
            browser.send_json(self.envelope("lane.screenshot.request", request_id, {}))
            self.assertEqual(request_id, companion.receive_json()["requestId"])
        for request_id in ("first", "refresh"):
            companion.send_json(self.envelope("lane.screenshot", request_id, {
                "screenshotId": request_id, "reason": "requested", "capturedAt": "now",
                "image": {"mimeType": "image/jpeg", "width": 8, "height": 8, "jpegBase64": "/9j/2Q=="},
            }))
        self.assertEqual("refresh", browser.receive_json()["requestId"])
        self.enterContext(self.client.websocket_connect(f"{self.path}/companion-ws", headers=self.lease))
        with self.assertRaises(WebSocketDisconnect) as replaced:
            companion.receive_json()
        self.assertEqual(4001, replaced.exception.code)
        corners = {"topLeft": {"x": .3, "y": .1}, "topRight": {"x": .7, "y": .1},
                   "bottomRight": {"x": .95, "y": .9}, "bottomLeft": {"x": .05, "y": .9}}
        browser.send_json(self.envelope("lane.quad.apply", "apply", {"screenshotId": "refresh", "corners": corners}))
        self.assertEqual("lane.error", browser.receive_json()["type"])
