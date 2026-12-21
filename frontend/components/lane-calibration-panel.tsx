'use client';

import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

import TeleBallCalibrationEditor from '@/components/tele-ball-calibration-editor';
import {
  laneRequest,
  laneDraft,
  laneQuad,
  type LaneControlMessage,
  type LanePoint,
  type LaneScreenshotMessage,
  type LaneDebugMetadata,
  type TeleBallDraft,
  isLaneImageSizeValid,
} from '@/lib/lane-calibration';

const CORNER_LABELS = ['oben links (Kopfpin-Linie)', 'oben rechts (Kopfpin-Linie)', 'unten rechts', 'unten links'];
const HANDLE_SIZE_CSS_PX = 44;
const MAGNIFIER_RADIUS_CSS_PX = 42;

export default function LaneCalibrationPanel({
  sessionId,
  connected,
  companionConnected,
  receiver,
  send,
  children,
  calibrationControls,
}: {
  sessionId: string;
  connected: boolean;
  companionConnected: boolean;
  receiver: React.RefObject<((message: LaneControlMessage) => void) | null>;
  send: (message: string) => boolean;
  children?: React.ReactNode;
  calibrationControls?: React.ReactNode;
}) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const imageRef = useRef<HTMLImageElement | null>(null);
  const [screenshot, setScreenshot] = useState<LaneScreenshotMessage | null>(null);
  const [debugImage, setDebugImage] = useState<HTMLImageElement | null>(null);
  const [points, setPoints] = useState<readonly LanePoint[]>([]);
  const [manual, setManual] = useState(false);
  const [dragging, setDragging] = useState<number | null>(null);
  const [pointer, setPointer] = useState<LanePoint | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState('Noch kein Kamerabild geladen.');
  const [open, setOpen] = useState(false);
  const [showTele, setShowTele] = useState(false);
  const [draftDirty, setDraftDirty] = useState(false);
  const pendingRequestRef = useRef<{ id: string; screenshotId?: string; ack?: 'lane.quad.applied' | 'lane.tele.applied'; applied: boolean } | null>(null);
  const timeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pointsRef = useRef<readonly LanePoint[]>([]);
  const dragStartRef = useRef<readonly LanePoint[] | null>(null);
  const dragStartDirtyRef = useRef(false);
  const launcherRef = useRef<HTMLButtonElement | null>(null);
  const modalRef = useRef<HTMLDivElement | null>(null);

  const updatePoints = (next: readonly LanePoint[]) => { pointsRef.current = next; setPoints(next); };

  const finishRequest = () => {
    pendingRequestRef.current = null;
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    timeoutRef.current = null;
    setBusy(false);
  };

  const failRequest = (detail: string) => {
    const request = pendingRequestRef.current;
    if (request?.screenshotId) {
      imageRef.current = null;
      setScreenshot(null);
      setDebugImage(null);
      setDraftDirty(false);
      setManual(false);
    }
    finishRequest();
    setError(request?.applied ? `Kalibrierung übernommen. Neues Kamerabild fehlt: ${detail}` : detail);
  };

  const startRequest = (id: string, screenshotId?: string, ack?: 'lane.quad.applied' | 'lane.tele.applied') => {
    pendingRequestRef.current = { id, screenshotId, ack, applied: false };
    if (timeoutRef.current) clearTimeout(timeoutRef.current);
    timeoutRef.current = setTimeout(() => {
      failRequest('Zeitüberschreitung bei der Companion-Anfrage.');
    }, 15_000);
  };

  useEffect(() => {
    receiver.current = (message) => {
      if (message.type === 'companion.status' || message.type === 'companion.command.applied' || message.type === 'companion.command.rejected') return;
      const request = pendingRequestRef.current;
      if (!request || message.sessionId !== sessionId || message.requestId !== request.id) return;
      if (message.type === 'lane.error') {
        failRequest(message.payload.message);
        return;
      }
      if (message.type === 'lane.quad.applied' || message.type === 'lane.tele.applied') {
        if (request.ack !== message.type || request.screenshotId !== message.payload.screenshotId) return;
        request.applied = true;
        setDraftDirty(false);
        setScreenshot(null);
        setManual(false);
        setStatus('Kalibrierung übernommen. Neues Kamerabild wird geladen…');
        return;
      }
      if (request.screenshotId && !request.applied) return;

      const image = new Image();
      image.onload = () => {
        if (pendingRequestRef.current !== request) return;
        if (image.naturalWidth !== message.payload.image.width || image.naturalHeight !== message.payload.image.height) {
          failRequest('Die Kamerabild-Abmessungen stimmen nicht.');
          return;
        }
        imageRef.current = image;
        setScreenshot(message);
        if (!message.payload.dual) setShowTele(false);
        const draft = laneDraft(message.payload);
        updatePoints(draft.points);
        setManual(draft.manual);
        setDraftDirty(false);
        setDebugImage(null);
        const encodedCrop = message.payload.debug?.pinDeck;
        if (encodedCrop && isLaneImageSizeValid(encodedCrop.width, encodedCrop.height)) {
          const crop = new Image();
          crop.onload = () => { if (imageRef.current === image) setDebugImage(crop); };
          crop.src = `data:${encodedCrop.mimeType};base64,${encodedCrop.jpegBase64}`;
        }
        finishRequest();
        setError(null);
        setStatus(request.applied
          ? request.ack === 'lane.tele.applied' ? 'Tele-Ballbahn übernommen.'
            : message.payload.dual ? 'Main/Wide-Bahn übernommen.' : 'Kalibrierung übernommen.'
          : 'Kamerabild ist aktuell.');
      };
      image.onerror = () => {
        if (pendingRequestRef.current === request) failRequest('Kamerabild konnte nicht angezeigt werden.');
      };
      image.src = `data:${message.payload.image.mimeType};base64,${message.payload.image.jpegBase64}`;
    };
    return () => {
      receiver.current = null;
      pendingRequestRef.current = null;
      imageRef.current = null;
      if (timeoutRef.current) clearTimeout(timeoutRef.current);
    };
  }, [receiver, sessionId]);

  useEffect(() => {
    if (!open) return;
    const previous = document.activeElement as HTMLElement | null;
    const focusable = () => modalRef.current?.querySelectorAll<HTMLElement>('button:not(:disabled), input:not(:disabled), [tabindex="0"]');
    const first = focusable()?.[0];
    first?.focus();
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { closeModal(); return; }
      if (event.key !== 'Tab') return;
      const items = focusable();
      if (!items?.length) return;
      const current = document.activeElement;
      const index = Array.from(items).indexOf(current as HTMLElement);
      if (event.shiftKey && (index <= 0 || index < 0)) { event.preventDefault(); items[items.length - 1].focus(); }
      else if (!event.shiftKey && (index === items.length - 1 || index < 0)) { event.preventDefault(); items[0].focus(); }
    };
    document.addEventListener('keydown', handleKey);
    return () => { document.removeEventListener('keydown', handleKey); previous?.focus(); };
  }, [open]);

  useEffect(() => {
    const canvas = canvasRef.current;
    const image = imageRef.current;
    if (!canvas || !image || !screenshot) return;
    const width = screenshot.payload.image.width;
    const height = screenshot.payload.image.height;
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
    const context = canvas.getContext('2d');
    if (!context) return;
    context.clearRect(0, 0, width, height);
    context.drawImage(image, 0, 0, width, height);

    context.strokeStyle = '#fb7185';
    context.lineWidth = Math.max(3, width / 320);
    context.beginPath();
    points.forEach((point, index) => {
      const x = point.x * width;
      const y = point.y * height;
      if (index === 0) context.moveTo(x, y);
      else context.lineTo(x, y);
    });
    if (points.length === 4) context.closePath();
    context.stroke();

    if (points.length >= 2) {
      context.strokeStyle = '#22d3ee';
      context.lineWidth = Math.max(4, width / 240);
      context.beginPath();
      context.moveTo(points[0].x * width, points[0].y * height);
      context.lineTo(points[1].x * width, points[1].y * height);
      context.stroke();
      context.fillStyle = '#cffafe';
      context.font = `700 ${Math.max(14, width / 45)}px sans-serif`;
      context.fillText('Kopfpin-Linie', points[0].x * width + 8, points[0].y * height - 12);
    }

    const cssScale = width / Math.max(1, canvas.getBoundingClientRect().width);
    const handleRadius = (HANDLE_SIZE_CSS_PX / 2) * cssScale;
    points.forEach((point, index) => {
      context.beginPath();
      context.arc(point.x * width, point.y * height, handleRadius, 0, Math.PI * 2);
      context.fillStyle = dragging === index ? '#facc15' : '#ffffff';
      context.fill();
      context.strokeStyle = '#9f1239';
      context.lineWidth = Math.max(2, cssScale * 2);
      context.stroke();
    });

    if (pointer) drawMagnifier(context, image, pointer, width, height, cssScale);
  }, [points, dragging, pointer, screenshot, open, showTele]);

  const requestScreenshot = () => {
    const request = laneRequest(sessionId, 'lane.screenshot.request', {});
    imageRef.current = null;
    setScreenshot(null);
    setManual(false);
    setDebugImage(null);
    updatePoints([]);
    setDraftDirty(false);
    setPointer(null);
    setDragging(null);
    dragStartRef.current = null;
    setBusy(true);
    startRequest(request.requestId);
    setError(null);
    setStatus('Kamerabild wird angefordert…');
    if (!send(JSON.stringify(request))) {
      finishRequest();
      setError('Live-Verbindung ist nicht bereit.');
    }
  };

  const applyCorners = () => {
    if (!screenshot || !connected || !companionConnected || pendingRequestRef.current) return;
    const draft = laneQuad(pointsRef.current);
    if (!draft) {
      setError('Eckpunkte bilden keine gültige Bahnfläche.');
      return;
    }
    sendCalibration('lane.quad.apply', { corners: draft });
  };

  const sendCalibration = (type: 'lane.quad.apply' | 'lane.tele.apply', draft: { corners: NonNullable<ReturnType<typeof laneQuad>> } | TeleBallDraft) => {
    if (!screenshot || !connected || !companionConnected || pendingRequestRef.current) return;
    const { screenshotId } = screenshot.payload;
    const request = laneRequest(sessionId, type, { screenshotId, ...draft });
    setBusy(true);
    startRequest(request.requestId, screenshotId, type === 'lane.tele.apply' ? 'lane.tele.applied' : 'lane.quad.applied');
    setError(null);
    setStatus('Kalibrierung wird übertragen…');
    if (!send(JSON.stringify(request))) {
      finishRequest();
      setError('Live-Verbindung ist nicht bereit.');
    }
  };

  const setDraftPoints = (next: readonly LanePoint[]) => {
    updatePoints(next);
    setError(null);
    setDraftDirty(true);
  };

  const pointerPosition = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    return {
      x: Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)),
      y: Math.max(0, Math.min(1, (event.clientY - rect.top) / rect.height)),
    };
  };

  const handlePointerDown = (event: React.PointerEvent<HTMLCanvasElement>) => {
    if (!screenshot || pendingRequestRef.current || !event.isPrimary || event.button !== 0) return;
    const position = pointerPosition(event);
    if (pointsRef.current.length < 4) {
      setDraftPoints([...pointsRef.current, position]);
      setPointer(null);
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    const radiusX = HANDLE_SIZE_CSS_PX / rect.width;
    const radiusY = HANDLE_SIZE_CSS_PX / rect.height;
    const nearest = points.map((point, index) => ({
      index,
      distance: Math.hypot((point.x - position.x) / radiusX, (point.y - position.y) / radiusY),
    })).sort((left, right) => left.distance - right.distance)[0];
    if (nearest.distance > 1) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    setDragging(nearest.index);
    dragStartRef.current = points;
    dragStartDirtyRef.current = draftDirty;
    setPointer(position);
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLCanvasElement>) => {
    if (dragging === null || !event.isPrimary || !dragStartRef.current) return;
    const position = pointerPosition(event);
    setPointer(position);
    setDraftPoints(pointsRef.current.map((point, i) => i === dragging ? position : point));
  };

  const stopDragging = (event: React.PointerEvent<HTMLCanvasElement>) => {
    if (event.currentTarget.hasPointerCapture(event.pointerId)) event.currentTarget.releasePointerCapture(event.pointerId);
    if (!event.isPrimary) return;
    const original = dragStartRef.current;
    if (event.type === 'pointercancel' && original) {
      updatePoints(original);
      setDraftDirty(dragStartDirtyRef.current);
    } else if (!manual && original && pointsRef.current.some((p, i) => p.x !== original[i].x || p.y !== original[i].y)) {
      applyCorners();
    }
    dragStartRef.current = null;
    setDragging(null);
    setPointer(null);
  };

  const debug = screenshot?.payload.debug;
  const dual = screenshot?.payload.dual;
  const closeModal = () => { finishRequest(); imageRef.current = null; setOpen(false); };
  const placeWithKeyboard = (event: React.KeyboardEvent<HTMLCanvasElement>) => {
    if (!manual || busy || points.length === 4) return;
    const cursor = pointer ?? { x: 0.5, y: 0.5 };
    const step = event.shiftKey ? 0.05 : 0.005;
    switch (event.key) {
      case 'ArrowLeft': setPointer({ ...cursor, x: Math.max(0, cursor.x - step) }); break;
      case 'ArrowRight': setPointer({ ...cursor, x: Math.min(1, cursor.x + step) }); break;
      case 'ArrowUp': setPointer({ ...cursor, y: Math.max(0, cursor.y - step) }); break;
      case 'ArrowDown': setPointer({ ...cursor, y: Math.min(1, cursor.y + step) }); break;
      case 'Enter': setDraftPoints([...points, cursor]); setPointer(null); break;
      default: return;
    }
    event.preventDefault();
  };
  const modal = open && typeof document !== 'undefined' ? createPortal(
    <div className="fixed inset-0 z-50 grid place-items-center bg-lane-950/70 p-3 backdrop-blur-sm" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) closeModal(); }}>
      <div ref={modalRef} role="dialog" aria-modal="true" aria-labelledby="lane-calibration-modal-title" className="flex max-h-[calc(100dvh-1.5rem)] w-full max-w-5xl flex-col overflow-hidden rounded-2xl border border-lane-700 bg-lane-950 shadow-2xl">
        <div className="flex shrink-0 items-center justify-between gap-3 border-b border-lane-800 px-4 py-3">
          <div><p className="eyebrow text-lane-400">Remote-Kalibrierung</p><h2 id="lane-calibration-modal-title" className="text-lg font-black text-white">{showTele ? 'Tele-Ballbahn einstellen' : 'Bahnecken einstellen'}</h2></div>
          <button type="button" onClick={closeModal} aria-label="Kalibrierung schließen" className="grid h-10 w-10 place-items-center rounded-full border border-lane-700 text-xl text-white focus:outline-none focus:ring-2 focus:ring-coral">×</button>
        </div>
        <div className="min-h-0 overflow-y-auto p-3 sm:p-5">
          {calibrationControls && (
            <div className="mb-4 rounded-xl border border-lane-700 p-3">
              {calibrationControls}
            </div>
          )}
          {dual && <div className="mb-3 flex flex-wrap gap-2">
            {(['Main/Wide-Bahn', 'Tele-Ballbahn'] as const).map((label, index) => <button
              key={label} type="button" aria-pressed={showTele === Boolean(index)} disabled={busy}
              onClick={() => setShowTele(Boolean(index))}
              className={`rounded-full border px-3 py-2 text-xs font-black ${showTele === Boolean(index) ? 'border-cyan-400 text-cyan-200' : 'border-lane-700 text-lane-200'}`}
            >{label}</button>)}
            <span className="self-center text-xs text-lane-300">{dual.teleBallCalibrated ? 'Tele-Ballbahn kalibriert' : 'Tele-Ballbahn noch nicht kalibriert'}</span>
          </div>}
          {showTele && screenshot && dual ? (
            dual.teleImage && dual.wideWindow ? <TeleBallCalibrationEditor
              key={screenshot.payload.screenshotId}
              main={screenshot.payload.image}
              tele={dual.teleImage}
              wideWindow={dual.wideWindow}
              disabled={busy || !connected || !companionConnected || draftDirty}
              onApply={(draft) => sendCalibration('lane.tele.apply', draft)}
            /> : <p role="status" className="space-y-1 rounded-xl border border-lane-700 p-3 text-sm text-lane-200">
              {!dual.wideWindow && <span className="block">Zuerst die Main/Wide-Bahn übernehmen.</span>}
              {!dual.teleImage && <span className="block">Kein aktuelles Tele-Bild verfügbar. Prüfe die Tele-Kamera am Companion und aktualisiere das Bild.</span>}
            </p>
          ) : <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_18rem]">
            <div className="min-w-0 overflow-hidden rounded-xl border border-lane-700 bg-black">
              {manual && <p className="px-3 py-2 text-sm font-bold text-white" aria-live="polite">{points.length < 4
                ? `${points.length + 1}/4: ${CORNER_LABELS[points.length]} antippen. Tastatur: Pfeiltasten und Eingabe.`
                : laneQuad(points) ? 'Vier Ecken gesetzt. Prüfen und übernehmen.' : 'Ungültige Bahnfläche. Ecken verschieben oder neu setzen.'}</p>}
              {screenshot ? <canvas ref={canvasRef} tabIndex={0} className="mx-auto block h-auto w-full touch-none" style={{
                aspectRatio: `${screenshot.payload.image.width} / ${screenshot.payload.image.height}`,
                maxWidth: `min(${screenshot.payload.image.width}px, ${(screenshot.payload.image.width / screenshot.payload.image.height) * 78}dvh)`,
              }} onPointerDown={handlePointerDown} onPointerMove={handlePointerMove} onPointerUp={stopDragging} onPointerCancel={stopDragging} onKeyDown={placeWithKeyboard} aria-label={dual ? 'Main/Wide-Bild für die Bahnecken' : 'Kamerabild für die Bahnecken'} /> : <div className="grid min-h-48 place-items-center px-6 text-center text-sm font-bold text-lane-300">{companionConnected ? 'Kamerabild anfordern, um die Bahn einzustellen.' : 'Companion ist nicht verbunden.'}</div>}
            </div>
            <aside className="space-y-3 rounded-xl border border-lane-800 bg-lane-900/70 p-3" aria-label="Pin-Debugstatus">
              <div className="flex items-center justify-between"><h3 className="font-black text-white">Pin-Deck</h3><span className="text-xs text-lane-400">Companion</span></div>
              {debugImage ? <div className="overflow-hidden rounded-lg border border-lane-700 bg-black"><div className="relative"><img src={debugImage.src} alt="Annotiertes Pin-Deck vom Companion" className="block h-auto w-full" />{debug?.pinDeck?.laneEndLine && <CropLine line={debug.pinDeck.laneEndLine} />}<span className="absolute bottom-1 left-1 rounded bg-black/70 px-1 text-[10px] font-bold text-amber-300">Kopfpin-Linie</span></div></div> : <div className="grid aspect-square place-items-center rounded-lg bg-black px-3 text-center text-xs text-lane-400">Kein Pin-Deck-Bild verfügbar.</div>}
              <DebugStatus debug={debug} />
            </aside>
          </div>}
          {showTele && draftDirty && <p className="mt-2 text-sm text-lane-200">Main/Wide-Änderungen zuerst übernehmen oder das Kamerabild aktualisieren.</p>}
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2"><p className="text-sm font-bold text-lane-300" aria-live="polite">{error ?? status}</p><div className="flex flex-wrap gap-2"><button type="button" onClick={requestScreenshot} disabled={busy || !connected || !companionConnected} className="rounded-full border border-lane-700 px-3 py-2 text-xs font-black text-lane-200 disabled:opacity-40">Aktualisieren</button>{!showTele && manual && points.length > 0 && <button type="button" disabled={busy} onClick={() => { setDraftPoints([]); setPointer(null); }} className="rounded-full border border-lane-700 px-3 py-2 text-xs font-black text-lane-200">Ecken neu setzen</button>}{!showTele && draftDirty && <button type="button" onClick={applyCorners} disabled={busy || !laneQuad(points) || !connected || !companionConnected} className="rounded-full bg-emerald-400 px-3 py-2 text-xs font-black text-emerald-950 disabled:opacity-40">Übernehmen</button>}</div></div>
        </div>
      </div>
    </div>, document.body,
  ) : null;

  return (
    <section className="soft-card p-4 sm:p-5" aria-labelledby="lane-calibration-title">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="eyebrow">Companion</p>
          <h2 id="lane-calibration-title" className="mt-1 text-lg font-black text-lane-900">Steuerung &amp; Kalibrierung</h2>
          <p className="mt-1 text-sm font-bold text-lane-600">{error ?? status}</p>
        </div>
        <button
          ref={launcherRef}
          type="button"
          onClick={() => {
            setOpen(true);
            setShowTele(false);
            if (connected && companionConnected) requestScreenshot();
          }}
          className="primary-action"
          aria-haspopup="dialog"
        >
          Kalibrierung öffnen
        </button>
      </div>
      {children}
      {modal}
    </section>
  );
}

function CropLine({ line }: { line: [number, number, number, number] }) {
  const dx = line[2] - line[0];
  const dy = line[3] - line[1];
  return <span className="pointer-events-none absolute h-0.5 origin-left bg-amber-400 shadow-[0_0_4px_rgba(245,158,11,0.9)]" style={{ left: `${line[0] * 100}%`, top: `${line[1] * 100}%`, width: `${Math.hypot(dx, dy) * 100}%`, transform: `rotate(${Math.atan2(dy, dx)}rad)` }} />;
}

function DebugStatus({ debug }: { debug?: LaneDebugMetadata | null }) {
  const status = debug?.pinStatus;
  const rows = status ? [
    [`Pins`, `${status.standing}/${status.total} oben · ${status.down} unten`],
    [`Referenz`, status.referenceAvailable ? 'verfügbar' : 'nicht verfügbar'],
    [`Zählen`, status.pinCountingArmed ? 'aktiv' : 'inaktiv'],
    [`Deck`, status.deckSettled ? 'ruhig' : 'wartet'],
    [`Auto-Referenz`, `${status.autoReferenceStatus}${status.autoReferenceReady ? ' · bereit' : ''}`],
  ] : [];
  return <dl className="space-y-1 text-xs">{rows.length ? rows.map(([label, value]) => <div key={label} className="flex justify-between gap-2 border-b border-lane-800 py-1"><dt className="text-lane-400">{label}</dt><dd className="text-right font-bold text-lane-100">{value}</dd></div>) : <div className="text-lane-400">Noch keine Debugdaten.</div>}</dl>;
}

function drawMagnifier(
  context: CanvasRenderingContext2D,
  image: HTMLImageElement,
  pointer: LanePoint,
  width: number,
  height: number,
  cssScale: number,
) {
  const radius = MAGNIFIER_RADIUS_CSS_PX * cssScale;
  const centerX = Math.max(radius, Math.min(width - radius, pointer.x * width));
  const centerY = Math.max(radius, pointer.y * height - radius * 1.7);
  const sourceRadius = radius / 2.4;
  context.save();
  context.beginPath();
  context.arc(centerX, centerY, radius, 0, Math.PI * 2);
  context.clip();
  context.drawImage(
    image,
    pointer.x * width - sourceRadius,
    pointer.y * height - sourceRadius,
    sourceRadius * 2,
    sourceRadius * 2,
    centerX - radius,
    centerY - radius,
    radius * 2,
    radius * 2,
  );
  context.strokeStyle = '#ffffff';
  context.lineWidth = Math.max(2, cssScale * 1.5);
  context.beginPath();
  context.moveTo(centerX - radius / 3, centerY);
  context.lineTo(centerX + radius / 3, centerY);
  context.moveTo(centerX, centerY - radius / 3);
  context.lineTo(centerX, centerY + radius / 3);
  context.stroke();
  context.restore();
  context.beginPath();
  context.arc(centerX, centerY, radius, 0, Math.PI * 2);
  context.strokeStyle = '#facc15';
  context.lineWidth = Math.max(3, cssScale * 2);
  context.stroke();
}
