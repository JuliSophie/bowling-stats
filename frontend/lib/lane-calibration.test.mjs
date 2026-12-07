import assert from 'node:assert/strict';
import test from 'node:test';
import { isLaneControlMessage, laneDraft, laneQuad } from './lane-calibration.ts';

const screenshot = {
  protocolVersion: 1, sessionId: 'session', requestId: 'request', type: 'lane.screenshot',
  payload: {
    screenshotId: 'frame', reason: 'requested', capturedAt: '2026-01-01T00:00:00Z',
    image: { mimeType: 'image/jpeg', width: 640, height: 360, jpegBase64: '/9j/2Q==' },
  },
};
const points = [{ x: 0.4, y: 0.2 }, { x: 0.65, y: 0.19 }, { x: 0.94, y: 0.9 }, { x: 0.05, y: 0.95 }];
const corners = { topLeft: points[0], topRight: points[1], bottomRight: points[2], bottomLeft: points[3] };

test('an oriented screenshot with no previous quad starts an empty manual draft', () => {
  for (const optional of [{}, { corners: null }]) {
    const message = { ...screenshot, payload: { ...screenshot.payload, ...optional } };
    assert.ok(isLaneControlMessage(message));
    assert.deepEqual(laneDraft(message.payload), { manual: true, points: [] });
  }
  for (const malformed of [false, {}, { ...corners, bottomLeft: { x: 2, y: 0 } }]) {
    assert.equal(isLaneControlMessage({ ...screenshot, payload: { ...screenshot.payload, corners: malformed } }), false);
  }
});

test('manual edits have exactly four named corners in placement order; seeded CameraX drafts stay legacy', () => {
  assert.deepEqual(laneQuad(points), corners);
  assert.deepEqual(laneDraft({ ...screenshot.payload, corners }), { manual: false, points });
  assert.deepEqual(laneDraft({ ...screenshot.payload, corners, calibrationMode: 'manual' }), { manual: true, points });
  for (const invalid of [
    points.slice(1), [...points, points[0]], [points[0], points[2], points[1], points[3]],
    [points[0], points[1], points[1], points[3]],
    [points[0], points[1], { x: 0.5, y: 0.18 }, points[3]],
    [points[0], points[1], { x: Infinity, y: 0.9 }, points[3]],
  ]) assert.equal(laneQuad(invalid), null);
});
