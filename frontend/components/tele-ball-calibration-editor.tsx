'use client';

import { useEffect, useState } from 'react';
import { teleBallDraft, type LaneImage, type LanePoint, type LaneWindow, type TeleBallDraft } from '@/lib/lane-calibration';

const MAIN_STEPS = ['Main: linke Bahnkante an der gemeinsamen Querlinie.', 'Main: rechte Bahnkante an derselben Querlinie.'];
const TELE_STEPS = [
  'Tele: linke Bahnkante auf Höhe des Fußpunkts von Pin 1.',
  'Tele: rechte Bahnkante auf Höhe des Fußpunkts von Pin 1.',
  'Tele: linke Bahnkante an der in Main markierten Querlinie.',
  'Tele: rechte Bahnkante an derselben Querlinie.',
];
const FULL_IMAGE: LaneWindow = [0, 0, 1, 1];

export default function TeleBallCalibrationEditor({ main, tele, wideWindow, disabled, onApply }: {
  main: LaneImage;
  tele: LaneImage;
  wideWindow: LaneWindow;
  disabled: boolean;
  onApply: (draft: TeleBallDraft) => void;
}) {
  const [marks, setMarks] = useState<LanePoint[]>([]);
  const [teleLoaded, setTeleLoaded] = useState<'loading' | 'ready' | 'failed'>('loading');
  useEffect(() => {
    const image = new Image();
    image.onload = () => setTeleLoaded(image.naturalWidth === tele.width && image.naturalHeight === tele.height ? 'ready' : 'failed');
    image.onerror = () => setTeleLoaded('failed');
    image.src = jpegUrl(tele);
    return () => { image.onload = null; image.onerror = null; };
  }, [tele]);

  const draft = teleBallDraft(marks.slice(0, 2), marks.slice(2));
  const add = (point: LanePoint) => setMarks(current => current.length < 6 ? [...current, point] : current);
  const currentStep = [...MAIN_STEPS, ...TELE_STEPS][marks.length];
  const editingDisabled = disabled || teleLoaded !== 'ready';
  return (
    <div className="space-y-3 rounded-xl border border-lane-700 p-3 text-sm text-lane-100">
      <p>Wähle eine in beiden Bildern sichtbare Querlinie ca. 4–8 m vor Pin 1. Markiere die Bahnkanten von links nach rechts. Die Einzelpin-Referenz wird separat am Companion eingerichtet.</p>
      <p aria-live="polite" className="font-bold text-cyan-200">
        {teleLoaded === 'failed' ? 'Tele-Bild konnte nicht geladen werden. Bitte aktualisieren.'
          : teleLoaded === 'loading' ? 'Tele-Bild wird geladen…'
            : currentStep ? `${marks.length + 1}/6: ${currentStep}`
              : draft ? 'Beide Querlinien prüfen und übernehmen.' : 'Punktreihenfolge ungültig. Bitte korrigieren.'}
      </p>
      <div className="grid gap-3 sm:grid-cols-2">
        <MarkImage image={main} window={wideWindow} title="Main/Wide · Ausschnitt" points={marks.slice(0, 2)} active={!editingDisabled && marks.length < 2} add={add} />
        {teleLoaded === 'ready' && <MarkImage image={tele} window={FULL_IMAGE} title="Tele · vollständiges Bild" points={marks.slice(2)} active={!editingDisabled && marks.length >= 2 && marks.length < 6} pinLine add={add} />}
      </div>
      <div className="flex flex-wrap gap-2">
        <button type="button" disabled={editingDisabled || marks.length === 0} onClick={() => setMarks(current => current.slice(0, -1))} className="rounded-full border border-lane-700 px-3 py-2 text-xs font-black disabled:opacity-40">Letzten Punkt entfernen</button>
        <button type="button" disabled={editingDisabled || !draft} onClick={() => { if (draft) onApply(draft); }} className="rounded-full bg-emerald-400 px-3 py-2 text-xs font-black text-emerald-950 disabled:opacity-40">Tele-Ballbahn übernehmen</button>
      </div>
    </div>
  );
}

function jpegUrl(image: LaneImage) {
  return `data:${image.mimeType};base64,${image.jpegBase64}`;
}

function MarkImage({ image, window: [left, top, right, bottom], title, points, active, pinLine, add }: {
  image: LaneImage;
  window: LaneWindow;
  title: string;
  points: LanePoint[];
  active: boolean;
  pinLine?: boolean;
  add: (point: LanePoint) => void;
}) {
  const [cursor, setCursor] = useState<LanePoint | null>(null);
  const { width, height } = image;
  const viewWidth = (right - left) * width;
  const viewHeight = (bottom - top) * height;
  const step = Math.max(1, viewWidth / 160);
  return (
    <figure className="min-w-0 rounded-lg bg-black p-1">
      <figcaption className="p-1 text-xs font-bold">{title}</figcaption>
      <svg
        viewBox={`${left * width} ${top * height} ${viewWidth} ${viewHeight}`}
        className={`mx-auto block h-auto w-full overflow-hidden ${active ? 'cursor-crosshair' : ''}`}
        style={{ maxWidth: `${(viewWidth / viewHeight) * 48}dvh` }}
        tabIndex={active ? 0 : undefined}
        aria-label={`${title}: Punkte antippen oder mit Pfeiltasten und Eingabe markieren`}
        onClick={(event) => {
          if (!active) return;
          const transform = event.currentTarget.getScreenCTM();
          if (!transform) return;
          const point = new DOMPoint(event.clientX, event.clientY).matrixTransform(transform.inverse());
          const x = point.x / width;
          const y = point.y / height;
          if (x >= left && x <= right && y >= top && y <= bottom) add({ x, y });
        }}
        onKeyDown={(event) => {
          if (!active) return;
          const point = cursor ?? { x: (left + right) / 2, y: (top + bottom) / 2 };
          switch (event.key) {
            case 'ArrowLeft': setCursor({ ...point, x: Math.max(left, point.x - step / width) }); break;
            case 'ArrowRight': setCursor({ ...point, x: Math.min(right, point.x + step / width) }); break;
            case 'ArrowUp': setCursor({ ...point, y: Math.max(top, point.y - step / height) }); break;
            case 'ArrowDown': setCursor({ ...point, y: Math.min(bottom, point.y + step / height) }); break;
            case 'Enter': add(point); break;
            default: return;
          }
          event.preventDefault();
        }}
      >
        <image href={jpegUrl(image)} width={width} height={height} />
        {[0, 2].map((index) => points[index + 1] && <line key={index}
          x1={points[index].x * width} y1={points[index].y * height}
          x2={points[index + 1].x * width} y2={points[index + 1].y * height}
          stroke={index === 0 && pinLine ? '#fbbf24' : '#22d3ee'} strokeWidth={2} vectorEffect="non-scaling-stroke"
        />)}
        {points.map((point, index) => <circle key={index} cx={point.x * width} cy={point.y * height} r={viewWidth / 100} fill="#fff" stroke="#0f172a" vectorEffect="non-scaling-stroke" />)}
        {active && cursor && <circle cx={cursor.x * width} cy={cursor.y * height} r={viewWidth / 80} fill="none" stroke="#fbbf24" strokeWidth={2} vectorEffect="non-scaling-stroke" />}
      </svg>
    </figure>
  );
}
