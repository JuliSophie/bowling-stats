import assert from 'node:assert/strict';
import test from 'node:test';
import { isLaneControlMessage, laneDraft, laneQuad, laneRequest, teleBallDraft } from './lane-calibration.ts';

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

test('dual screenshots carry a separate Tele JPEG and a Main-only crop', () => {
  const payload = { ...screenshot.payload, corners, calibrationMode: 'manual' };
  const teleImage = { ...payload.image, width: 360, height: 640 };
  const dual = { teleImage, wideWindow: [.24, .28, .76, .48], teleBallCalibrated: false };
  assert.ok(isLaneControlMessage({ ...screenshot, payload: { ...payload, dual } }));
  assert.ok(isLaneControlMessage({ ...screenshot, payload: { ...payload, dual: { teleBallCalibrated: false } } }));
  assert.equal(laneDraft(payload).manual, true);
  for (const invalid of [{ ...dual, wideWindow: [.76, .28, .24, .48] }, { ...dual, teleImage: { ...teleImage, width: 3000 } }]) {
    assert.equal(isLaneControlMessage({ ...screenshot, payload: { ...payload, dual: invalid } }), false);
  }
});

test('six clicks send distinct cross-line and Pin-1 points without the Main area threshold', () => {
  const wideNear = [{ x: .31, y: .38 }, { x: .69, y: .39 }];
  const tele = [{ x: .47, y: .2 }, { x: .53, y: .2 }, { x: .46, y: .25 }, { x: .54, y: .26 }];
  assert.equal(laneQuad([tele[0], tele[1], tele[3], tele[2]]), null);
  assert.deepEqual(teleBallDraft(wideNear, tele), {
    wideNear, corners: { topLeft: tele[0], topRight: tele[1], bottomRight: tele[3], bottomLeft: tele[2] },
  });
  assert.equal(teleBallDraft([...wideNear].reverse(), tele), null);
  assert.equal(teleBallDraft(wideNear, tele.slice(0, 3)), null);
  const request = laneRequest('session', 'lane.tele.apply', { screenshotId: 'paired', ...teleBallDraft(wideNear, tele) });
  assert.equal(request.payload.screenshotId, 'paired');
  assert.ok(isLaneControlMessage({ ...request, type: 'lane.tele.applied', payload: { screenshotId: 'paired' } }));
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
