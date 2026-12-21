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

    def test_dual_tele_apply_is_private_and_requires_matching_ack_before_refresh(self):
        companion = self.enterContext(self.client.websocket_connect(f"{self.path}/companion-ws", headers=self.lease))
        browser = self.enterContext(self.client.websocket_connect(f"{self.path}/ws"))
        other = self.enterContext(self.client.websocket_connect(f"{self.path}/ws"))
        for socket, count in [(browser, 3), (other, 2)]:
            for _ in range(count):
                socket.receive_json()

        corners = {"topLeft": {"x": .47, "y": .2}, "topRight": {"x": .53, "y": .2},
                   "bottomRight": {"x": .54, "y": .28}, "bottomLeft": {"x": .46, "y": .28}}
        image = {"mimeType": "image/jpeg", "width": 1280, "height": 720, "jpegBase64": "/9j/2Q=="}
        frame = {"screenshotId": "main-tele", "reason": "requested", "capturedAt": "now",
                 "image": image, "corners": corners, "calibrationMode": "manual",
                 "dual": {"teleImage": image, "wideWindow": [.2, .25, .7, .5], "teleBallCalibrated": False}}
        browser.send_json(self.envelope("lane.screenshot.request", "capture", {}))
        self.assertEqual("capture", companion.receive_json()["requestId"])
        companion.send_json(self.envelope("lane.screenshot", "capture", frame))
        self.assertEqual(frame, browser.receive_json()["payload"])

        line = [{"x": .28, "y": .39}, {"x": .62, "y": .40}]
        apply = self.envelope("lane.tele.apply", "apply", {"screenshotId": "main-tele", "wideNear": line, "corners": corners})
        other.send_json(apply)
        self.assertEqual("lane.error", other.receive_json()["type"])
        browser.send_json({**apply, "sessionId": "wrong-session"})
        self.assertEqual("lane.error", browser.receive_json()["type"])
        browser.send_json(apply)
        self.assertEqual(apply, companion.receive_json())

        refresh = self.envelope("lane.screenshot", "apply", {**frame, "screenshotId": "refresh", "reason": "applied",
                                                             "dual": {**frame["dual"], "teleBallCalibrated": True}})
        companion.send_json(refresh)  # A screenshot alone does not acknowledge a write.
        companion.send_json(self.envelope("lane.quad.applied", "apply", {"screenshotId": "main-tele"}))
        companion.send_json(self.envelope("lane.tele.applied", "apply", {"screenshotId": "different-frame"}))
        ack = self.envelope("lane.tele.applied", "apply", {"screenshotId": "main-tele"})
        companion.send_json(ack)
        companion.send_json(refresh)
        self.assertEqual(ack, browser.receive_json())
        self.assertEqual(refresh, browser.receive_json())
        browser.send_json({**apply, "requestId": "stale"})
        self.assertEqual("lane.error", browser.receive_json()["type"])

    def test_dual_payload_rejects_bad_image_crop_and_cross_line(self):
        image = {"mimeType": "image/jpeg", "width": 1280, "height": 720, "jpegBase64": "/9j/2Q=="}
        frame = {"screenshotId": "id", "reason": "requested", "capturedAt": "now", "image": image}
        _validate_companion_lane_message(self.envelope("lane.screenshot", "capture", {
            **frame, "dual": {"teleBallCalibrated": False},
        }))
        for field in ({"teleImage": {**image, "width": 5000}}, {"wideWindow": [.2, .2, .5, .5]}):
            with self.assertRaises(ValueError):
                _validate_companion_lane_message(self.envelope("lane.screenshot", "capture", {
                    **frame, "dual": {"teleBallCalibrated": False, **field},
                }))
        point = {"x": .1, "y": .2}
        corners = dict.fromkeys(("topLeft", "topRight", "bottomRight", "bottomLeft"), point)
        for line in ([point], [point, point], [point, {"x": True, "y": .3}]):
            with self.assertRaises(ValueError):
                _validate_browser_lane_message(self.envelope("lane.tele.apply", "apply", {
                    "screenshotId": "id", "wideNear": line, "corners": corners,
                }))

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
