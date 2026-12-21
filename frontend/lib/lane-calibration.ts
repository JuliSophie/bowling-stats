export const LANE_PROTOCOL_VERSION = 1 as const;
export const MAX_LANE_IMAGE_EDGE = 2048;
export const MAX_LANE_IMAGE_PIXELS = 4_000_000;

export type LanePoint = { x: number; y: number };
export type LaneCorners = {
  topLeft: LanePoint;
  topRight: LanePoint;
  bottomRight: LanePoint;
  bottomLeft: LanePoint;
};
export type LaneImage = { mimeType: 'image/jpeg'; width: number; height: number; jpegBase64: string };
export type LaneWindow = [number, number, number, number];
export type TeleBallDraft = { wideNear: [LanePoint, LanePoint]; corners: LaneCorners };
const cornerNames = ['topLeft', 'topRight', 'bottomRight', 'bottomLeft'] as const;

function normalizedPoint(point: unknown): point is LanePoint {
  return typeof point === 'object' && point !== null && 'x' in point && 'y' in point
    && typeof point.x === 'number' && point.x >= 0 && point.x <= 1
    && typeof point.y === 'number' && point.y >= 0 && point.y <= 1;
}

export function laneDraft(payload: LaneScreenshotMessage['payload']) {
  const { corners } = payload;
  return {
    manual: !corners || payload.calibrationMode === 'manual',
    points: corners ? cornerNames.map(name => corners[name]) : [],
  };
}

export function laneQuad(points: readonly LanePoint[]): LaneCorners | null {
  if (points.length !== 4 || !points.every(normalizedPoint)) return null;
  const [topLeft, topRight, bottomRight, bottomLeft] = points;
  if (topLeft.x >= topRight.x || bottomLeft.x >= bottomRight.x ||
      topLeft.y >= bottomLeft.y || topRight.y >= bottomRight.y) return null;
  let twiceArea = 0;
  for (const [i, a] of points.entries()) {
    const b = points[(i + 1) % 4];
    const c = points[(i + 2) % 4];
    if ((b.x - a.x) * (c.y - b.y) <= (b.y - a.y) * (c.x - b.x)) return null;
    twiceArea += a.x * b.y - a.y * b.x;
  }
  return twiceArea > 0.01 ? { topLeft, topRight, bottomRight, bottomLeft } : null;
}

export function teleBallDraft(wide: readonly LanePoint[], tele: readonly LanePoint[]): TeleBallDraft | null {
  if (wide.length !== 2 || tele.length !== 4 || ![...wide, ...tele].every(normalizedPoint)) return null;
  const [left, right] = wide;
  const [topLeft, topRight, bottomLeft, bottomRight] = tele;
  if (left.x >= right.x || topLeft.x >= topRight.x || bottomLeft.x >= bottomRight.x ||
      topLeft.y >= bottomLeft.y || topRight.y >= bottomRight.y) return null;
  // Tele can occupy a narrow part of the original image; the Companion validates
  // the physical projection and minimum height in native pixels.
  return { wideNear: [left, right], corners: { topLeft, topRight, bottomRight, bottomLeft } };
}

export type LaneDebugMetadata = {
  pinDeck?: {
    mimeType: 'image/jpeg';
    width: number;
    height: number;
    jpegBase64: string;
    laneEndLine?: [number, number, number, number];
  };
  pinStatus?: {
    standing: number;
    total: number;
    down: number;
    referenceAvailable: boolean;
    pinCountingArmed: boolean;
    deckSettled: boolean;
    autoReferenceStatus: string;
    autoReferenceReady: boolean;
  };
};

type LaneEnvelope<TType extends string, TPayload> = {
  protocolVersion: typeof LANE_PROTOCOL_VERSION;
  type: TType;
  sessionId: string;
  requestId: string;
  payload: TPayload;
};

export type LaneScreenshotMessage = LaneEnvelope<
  'lane.screenshot',
  {
    screenshotId: string;
    reason: string;
    capturedAt: string;
    image: LaneImage;
    corners?: LaneCorners | null;
    calibrationMode?: 'manual';
    debug?: LaneDebugMetadata | null;
    dual?: { teleImage?: LaneImage; wideWindow?: LaneWindow; teleBallCalibrated: boolean };
  }
>;

export type LaneControlMessage =
  | LaneScreenshotMessage
  | LaneEnvelope<'lane.quad.applied', { screenshotId: string }>
  | LaneEnvelope<'lane.tele.applied', { screenshotId: string }>
  | LaneEnvelope<'companion.status', CompanionStatus>
  | LaneEnvelope<'companion.command.applied', { command: CompanionCommand } & Partial<CompanionStatus>>
  | LaneEnvelope<'companion.command.rejected', { command: CompanionCommand; message: string }>
  | LaneEnvelope<'lane.error', { message: string }>;

export type CompanionStatus = {
  batteryPercent: number | null;
  charging: boolean;
  dimmed: boolean;
  zoom: number;
  laneLocked: boolean;
  pinsMarked: boolean;
  ready: boolean;
};

export type CompanionCommand = 'calibrate' | 'accept-lane' | 'mark-pins' | 'clear-track' | 'set-zoom' | 'status';

export type LaneBrowserMessage =
  | LaneEnvelope<'lane.screenshot.request', Record<string, never>>
  | LaneEnvelope<'lane.quad.apply', { screenshotId: string; corners: LaneCorners }>
  | LaneEnvelope<'lane.tele.apply', { screenshotId: string } & TeleBallDraft>
  | LaneEnvelope<'companion.command', { command: CompanionCommand; zoom?: number }>;

export function isLaneControlMessage(value: unknown): value is LaneControlMessage {
  if (!value || typeof value !== 'object') return false;
  const message = value as Partial<LaneControlMessage>;
  return (
    message.protocolVersion === LANE_PROTOCOL_VERSION &&
    typeof message.sessionId === 'string' &&
    typeof message.requestId === 'string' &&
    (message.type === 'lane.screenshot' || message.type === 'lane.quad.applied' || message.type === 'lane.tele.applied' || message.type === 'lane.error'
      || message.type === 'companion.status' || message.type === 'companion.command.applied' || message.type === 'companion.command.rejected') &&
    Boolean(message.payload && typeof message.payload === 'object')
    && (message.type !== 'lane.screenshot' || isLaneScreenshotPayload(message.payload))
  );
}

function isLaneScreenshotPayload(payload: unknown): payload is LaneScreenshotMessage['payload'] {
  if (!payload || typeof payload !== 'object') return false;
  const candidate = payload as LaneScreenshotMessage['payload'];
  if (typeof candidate.screenshotId !== 'string' || !candidate.screenshotId ||
      typeof candidate.reason !== 'string' || !candidate.reason || typeof candidate.capturedAt !== 'string' || !candidate.capturedAt) return false;
  const corners = candidate.corners;
  if (corners != null && (typeof corners !== 'object' || !cornerNames.every(name => normalizedPoint(corners[name])))) return false;
  if (!isLaneImage(candidate.image, 2_000_000)) return false;
  const dual = candidate.dual;
  if (dual !== undefined) {
    if (!dual || typeof dual.teleBallCalibrated !== 'boolean' ||
        (dual.teleImage !== undefined && !isLaneImage(dual.teleImage, 600_000))) return false;
    const window = dual.wideWindow;
    if (window !== undefined && (!corners || !Array.isArray(window) || window.length !== 4 ||
        !window.every(value => Number.isFinite(value) && value >= 0 && value <= 1) ||
        window[0] >= window[2] || window[1] >= window[3])) return false;
  }
  const debug = candidate.debug;
  if (debug == null) return true;
  const crop = debug.pinDeck;
  if (crop && (!isLaneImageSizeValid(crop.width, crop.height) || crop.width > 1024 || crop.height > 1024 || typeof crop.jpegBase64 !== 'string' || crop.jpegBase64.length > 600_000 || (crop.laneEndLine && (crop.laneEndLine.length !== 4 || crop.laneEndLine.some((value) => !Number.isFinite(value) || value < 0 || value > 1))))) return false;
  const status = debug.pinStatus;
  return !status || [status.standing, status.total, status.down].every((value) => Number.isInteger(value) && value >= 0 && value <= 10)
    && [status.referenceAvailable, status.pinCountingArmed, status.deckSettled, status.autoReferenceReady].every((value) => typeof value === 'boolean')
    && typeof status.autoReferenceStatus === 'string' && status.autoReferenceStatus.length <= 160;
}

function isLaneImage(image: LaneImage | undefined, maxChars: number): boolean {
  return Boolean(image && image.mimeType === 'image/jpeg' && isLaneImageSizeValid(image.width, image.height) &&
    typeof image.jpegBase64 === 'string' && image.jpegBase64.length > 0 && image.jpegBase64.length <= maxChars);
}

export function laneRequest(
  sessionId: string,
  type: LaneBrowserMessage['type'],
  payload: LaneBrowserMessage['payload'],
): LaneBrowserMessage {
  return {
    protocolVersion: LANE_PROTOCOL_VERSION,
    type,
    sessionId,
    requestId: crypto.randomUUID(),
    payload,
  } as LaneBrowserMessage;
}

export function isLaneImageSizeValid(width: number, height: number): boolean {
  return Number.isInteger(width) && Number.isInteger(height) && width > 0 && height > 0
    && width <= MAX_LANE_IMAGE_EDGE && height <= MAX_LANE_IMAGE_EDGE
    && width * height <= MAX_LANE_IMAGE_PIXELS;
}
