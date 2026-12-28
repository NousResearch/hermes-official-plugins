/**
 * The workspace viewer's inspection controls: surface modes, camera menu, Details panel and the animation timeline.
 * Chat cards don't mount any of this; they keep their small toolbar (views.tsx::ModelViewer with `compact`).
 */

import {
  Button,
  Codicon,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger
} from '@hermes/plugin-sdk'
import { type CSSProperties, type RefObject, useEffect, useState } from 'react'

import { CAMERA_PRESETS, type CameraPreset, type ModelDetails, SURFACE_MODES, type SurfaceMode } from './inspect.ts'
import type { ModelStats } from './stage.ts'

const PANEL = 'color-mix(in srgb, var(--ui-bg-elevated, #1b1d22) 94%, transparent)'

export const I = {
  // The bar itself lets drags through to the model; only its groups take the pointer.
  bar: { position: 'absolute', top: 6, left: 6, right: 6, display: 'flex', flexWrap: 'wrap', alignItems: 'flex-start', justifyContent: 'space-between', gap: 6, pointerEvents: 'none' },
  group: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 2, padding: 2, borderRadius: 6, background: PANEL, border: '1px solid var(--ui-stroke-secondary)', pointerEvents: 'auto' },
  bottom: { position: 'absolute', left: 6, right: 6, top: 48, bottom: 6, display: 'flex', flexDirection: 'column', justifyContent: 'flex-end', alignItems: 'flex-start', gap: 6, pointerEvents: 'none' },
  timeline: { width: '100%', boxSizing: 'border-box', display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 4, padding: '2px 8px 2px 2px', borderRadius: 6, background: PANEL, border: '1px solid var(--ui-stroke-secondary)', fontSize: 12, color: 'var(--ui-text-secondary)', fontVariantNumeric: 'tabular-nums', pointerEvents: 'auto' },
  details: { width: 'min(270px, 100%)', flex: '0 1 auto', minHeight: 0, boxSizing: 'border-box', overflowY: 'auto', padding: '8px 10px', borderRadius: 8, background: PANEL, border: '1px solid var(--ui-stroke-secondary)', fontSize: 12, lineHeight: 1.5, color: 'var(--ui-text-secondary)', fontVariantNumeric: 'tabular-nums', pointerEvents: 'auto', userSelect: 'text', backdropFilter: 'blur(14px)' },
  heading: { marginTop: 8, fontSize: 11, fontWeight: 600, color: 'var(--ui-text-tertiary)' },
  row: { display: 'flex', justifyContent: 'space-between', gap: 12 },
  value: { color: 'var(--ui-text-primary, var(--ui-text))', textAlign: 'right', overflowWrap: 'anywhere' },
  on: { color: 'var(--ui-accent)', background: 'var(--ui-control-active-background, rgba(127,127,127,.18))' }
} satisfies Record<string, CSSProperties>

/** True while the element is at least `min` px wide; drives labels-or-menu for the surface modes. */
export function useWide(ref: RefObject<HTMLElement | null>, min: number): boolean {
  const [wide, setWide] = useState(false)
  useEffect(() => {
    const el = ref.current
    if (!el) {
      return
    }
    const measure = () => setWide(el.clientWidth >= min)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(el)
    return () => observer.disconnect()
  }, [ref, min])
  return wide
}

export function SurfacePicker({ mode, onPick, wide }: { mode: SurfaceMode; onPick: (mode: SurfaceMode) => void; wide: boolean }) {
  if (wide) {
    return (
      <div aria-label="Surface" role="group" style={I.group}>
        {SURFACE_MODES.map(m => (
          <Button
            aria-pressed={m.id === mode}
            data-meshy-surface={m.id}
            key={m.id}
            onClick={() => onPick(m.id)}
            size="sm"
            style={m.id === mode ? I.on : undefined}
            title={m.hint}
            variant="ghost"
          >
            {m.label}
          </Button>
        ))}
      </div>
    )
  }
  return (
    <div style={I.group}>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button data-meshy-surface-menu size="sm" title="Surface" variant="ghost">
            {SURFACE_MODES.find(m => m.id === mode)?.label} <Codicon name="chevron-down" size={12} />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="start" style={{ minWidth: 150 }}>
          {SURFACE_MODES.map(m => (
            <DropdownMenuItem data-meshy-surface={m.id} key={m.id} onSelect={() => onPick(m.id)} title={m.hint}>
              <span style={{ flex: 1 }}>{m.label}</span>
              {m.id === mode && <Codicon name="check" />}
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  )
}

export function CameraMenu({
  onView,
  onFrame,
  onReset,
  keep,
  onKeep
}: {
  onView: (preset: CameraPreset) => void
  onFrame: () => void
  onReset: () => void
  /** Hold this view when another model is opened, to compare versions from the same angle. */
  keep: boolean
  onKeep: (on: boolean) => void
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button data-meshy-camera size="sm" title="Camera views" variant="ghost">
          <Codicon name="device-camera" /> View <Codicon name="chevron-down" size={12} />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" style={{ minWidth: 210 }}>
        {CAMERA_PRESETS.map(p => (
          <DropdownMenuItem data-meshy-view={p.id} key={p.id} onSelect={() => onView(p.id)}>
            {p.label}
          </DropdownMenuItem>
        ))}
        <DropdownMenuSeparator />
        <DropdownMenuItem data-meshy-view="frame" onSelect={onFrame} title="Fit the model as it is posed now, from this angle">
          Fit to view
        </DropdownMenuItem>
        <DropdownMenuItem data-meshy-view="reset" onSelect={onReset}>
          Reset view
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        <DropdownMenuItem data-meshy-view="keep" onSelect={() => onKeep(!keep)} title="Open the next model from this same angle">
          <span style={{ flex: 1 }}>Keep view between models</span>
          {keep && <Codicon name="check" />}
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

const megabytes = (bytes: number) => (bytes >= 1048576 ? `${Math.round(bytes / 1048576)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`)
const length = (n: number) => (n >= 100 ? n.toFixed(0) : n >= 1 ? n.toFixed(2) : n.toPrecision(2))

function Row({ label, value }: { label: string; value: string }) {
  return (
    <div style={I.row}>
      <span>{label}</span>
      <span style={I.value}>{value}</span>
    </div>
  )
}

/** What the file holds: `read` is called again while an image is still decoding, so its size fills in. */
export function DetailsPanel({ stats, metric, read }: { stats: ModelStats; metric: boolean; read: () => ModelDetails | null }) {
  const [details, setDetails] = useState<ModelDetails | null>(null)
  useEffect(() => {
    let tries = 0
    let timer = 0
    const poll = () => {
      const next = read()
      setDetails(next)
      if (next?.textures.some(t => !t.width) && ++tries < 20) {
        timer = window.setTimeout(poll, 300)
      }
    }
    poll()
    return () => window.clearTimeout(timer)
    // A new model has new stats; `read` always asks the current stage.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stats])
  if (!details) {
    return null
  }
  const unit = metric ? ' m' : ''
  const [w, h, d] = stats.sizeMeters
  return (
    <section aria-label="Model details" data-meshy-details style={I.details}>
      <div style={{ ...I.heading, marginTop: 0 }}>Geometry</div>
      <Row label="Triangles" value={Math.round(stats.triangles).toLocaleString()} />
      <Row label="Vertices" value={stats.vertices.toLocaleString()} />
      <Row label="Meshes" value={`${stats.meshes}`} />
      <Row label="Draw calls" value={`${details.drawCalls}`} />
      <Row label="UVs" value={details.uvs === 'all' ? 'Yes' : details.uvs === 'none' ? 'None' : 'Some meshes'} />
      <Row label={metric ? 'Size (W × H × D)' : 'Size (file units)'} value={`${length(w)} × ${length(h)} × ${length(d)}${unit}`} />
      <Row label="Grid square" value={`${length(stats.gridSquare)}${unit}`} />
      <div style={I.heading}>Materials and textures</div>
      <Row label="Materials" value={`${stats.materials}`} />
      {details.textures.map((t, i) => (
        <Row key={`${t.use}-${i}`} label={t.use} value={t.width ? `${t.width} × ${t.height}` : 'Not decoded'} />
      ))}
      {details.textures.length === 0 && <div>No textures</div>}
      {details.textureBytes > 0 && <Row label="Texture memory (uncompressed)" value={megabytes(details.textureBytes)} />}
      <div style={I.heading}>Rig and animation</div>
      {details.joints ? <Row label="Joints" value={`${details.joints}`} /> : <div>No rig</div>}
      {details.joints > 0 && <Row label="Skinned meshes" value={`${details.skinnedMeshes}`} />}
      {details.morphTargets > 0 && <Row label="Morph targets" value={`${details.morphTargets}`} />}
      {details.clips.map((c, i) => (
        <Row key={`${c.name}-${i}`} label={c.name} value={`${c.seconds.toFixed(2)} s`} />
      ))}
    </section>
  )
}

const SPEEDS = [0.25, 0.5, 1, 2]
/** glTF stores no frame rate; Meshy's clips are authored at 30 fps. */
const FRAME = 1 / 30

export function Timeline({
  playing,
  onPlay,
  time,
  duration,
  onSeek,
  loop,
  onLoop,
  speed,
  onSpeed
}: {
  playing: boolean
  onPlay: () => void
  time: number
  duration: number
  /** `pause` when the user steps: a playing clip would run past the frame at once. */
  onSeek: (seconds: number, pause: boolean) => void
  loop: boolean
  onLoop: (on: boolean) => void
  speed: number
  onSpeed: (speed: number) => void
}) {
  const step = (by: number, icon: string, label: string) => (
    <Button
      aria-label={label}
      data-meshy-step={by > 0 ? 'next' : 'previous'}
      onClick={() => onSeek(Math.max(0, Math.min(duration, time + by)), true)}
      size="icon"
      title={label}
      variant="ghost"
    >
      <Codicon name={icon} />
    </Button>
  )
  const loopLabel = loop ? 'Loop (on)' : 'Loop (off: play once)'
  const label = playing ? 'Pause animation' : 'Play animation'
  return (
    <div style={I.timeline}>
      <Button aria-label={label} data-meshy-play={playing ? 'playing' : 'paused'} onClick={onPlay} size="icon" title={label} variant="ghost">
        <Codicon name={playing ? 'debug-pause' : 'play'} />
      </Button>
      {step(-FRAME, 'chevron-left', 'Back 1/30 s')}
      {step(FRAME, 'chevron-right', 'Forward 1/30 s')}
      <input
        aria-label="Animation position"
        data-meshy-scrub
        max={duration}
        min={0}
        onChange={e => onSeek(Number(e.currentTarget.value), false)}
        step={0.01}
        style={{ flex: '1 1 80px', minWidth: 60, accentColor: 'var(--ui-accent)', cursor: 'pointer' }}
        type="range"
        value={Math.min(time, duration)}
      />
      <span data-meshy-time>
        {time.toFixed(2)} / {duration.toFixed(2)} s
      </span>
      <Button aria-label={loopLabel} aria-pressed={loop} data-meshy-loop onClick={() => onLoop(!loop)} size="sm" style={loop ? I.on : undefined} title={loopLabel} variant="ghost">
        Loop
      </Button>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button data-meshy-speed size="sm" title="Playback speed" variant="ghost">
            {speed}× <Codicon name="chevron-down" size={12} />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" style={{ minWidth: 90 }}>
          {SPEEDS.map(s => (
            <DropdownMenuItem data-meshy-speed-value={s} key={s} onSelect={() => onSpeed(s)}>
              <span style={{ flex: 1 }}>{s}×</span>
              {s === speed && <Codicon name="check" />}
            </DropdownMenuItem>
          ))}
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  )
}
