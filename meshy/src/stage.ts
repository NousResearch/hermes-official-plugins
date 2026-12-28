/**
 * The three.js stage: owns one WebGLRenderer, a camera with orbit controls, studio lighting, and
 * whichever model is loaded (GLB/glTF, FBX, OBJ, STL, USDZ or 3MF: see parse-model.ts). Plain DOM + three, no React: the React side mounts a <div>, hands it to
 * `createStage`, and calls `dispose()` on unmount, so a scrolled-away transcript card frees its GPU
 * context instead of leaking one per message (Chromium caps live WebGL contexts at ~16).
 */

import {
  ACESFilmicToneMapping,
  AmbientLight,
  type AnimationAction,
  type AnimationClip,
  AnimationMixer,
  Box3,
  LoopOnce,
  LoopRepeat,
  Clock,
  Color,
  DirectionalLight,
  GridHelper,
  type Material,
  type Mesh,
  type Object3D,
  PerspectiveCamera,
  PMREMGenerator,
  Scene,
  SRGBColorSpace,
  Vector3,
  WebGLRenderer
} from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import { RoomEnvironment } from 'three/examples/jsm/environments/RoomEnvironment.js'

import { CAMERA_PRESETS, type CameraPreset, createInspector, fitDistance, type Inspector, type ModelDetails, type SurfaceMode } from './inspect.ts'
import { type ParseOptions, parseModel } from './parse-model.ts'

export interface ModelStats {
  triangles: number
  vertices: number
  meshes: number
  materials: number
  sizeMeters: [number, number, number]
  /** Side of one grid square, in the same units as the size. */
  gridSquare: number
  /** Animation clip names, in file order (rigged/animated Meshy GLBs carry walk, run, ...). */
  animations: string[]
}

/** A view that carries over to a model of another size and shape: the angle, and closeness and pan relative to a full fit. */
export interface CameraView {
  dir: [number, number, number]
  /** Camera distance ÷ the distance that just fits the whole model. */
  zoom: number
  /** Look-at point from the model's centre, in model sizes. */
  pan: [number, number, number]
}

export interface Stage {
  /** `options.name` picks the loader by extension (default glTF/GLB); `options.siblings` carries an OBJ's .mtl/texture. */
  load: (bytes: ArrayBuffer, options?: ParseOptions) => Promise<ModelStats>
  setAutoRotate: (on: boolean) => void
  setWireframe: (on: boolean) => void
  /** Material (the model's own), clay, normals or x-ray. Kept for a model loaded later. */
  setSurface: (mode: SurfaceMode) => void
  /** Bones and joints over the model; nothing is drawn for a model without a rig. */
  setSkeleton: (on: boolean) => void
  setGrid: (on: boolean) => void
  resetView: () => void
  /** Look at the model from one side, fitted to the viewport. */
  viewFrom: (preset: CameraPreset) => void
  /** Fit the model as posed now, keeping the current viewing direction. */
  frame: () => void
  /** The current camera, or null before a model is loaded. */
  cameraView: () => CameraView | null
  setCameraView: (view: CameraView) => void
  /** Texture, rig and draw facts; null before a model is loaded. */
  details: () => ModelDetails | null
  /** Playback speed (1 = as authored); applies to later clips too. */
  setSpeed: (speed: number) => void
  /** Clip names of the loaded model (empty for a static mesh). */
  listClips: () => string[]
  /** Switch to a clip by name or index; it loops. Returns the index now playing, or -1. */
  playClip: (clip: number | string) => number
  /** Pause or resume the current clip (keeps its pose while paused). */
  setPlaying: (on: boolean) => void
  /** Loop the clip (default) or play it once and hold the last pose. */
  setLoop: (on: boolean) => void
  /** Jump the current clip to `seconds` (clamped); keeps the paused/playing state. */
  seek: (seconds: number) => void
  /** Where the current clip is: time and duration in seconds; `playing` turns false when a play-once clip ends. */
  clipState: () => { time: number; duration: number; playing: boolean }
  snapshot: () => string
  dispose: () => void
}

/** A CSS colour as #rrggbb. Theme variables resolve to forms three.js cannot parse (color-mix(...)), so let the
 *  browser paint it and read the pixel back; an invalid value keeps the fallback. */
export function cssHex(value: string, fallback = '#1b1d22'): string {
  try {
    const canvas = document.createElement('canvas')
    canvas.width = canvas.height = 1
    const g = canvas.getContext('2d')
    if (!g) {
      return fallback
    }
    g.fillStyle = fallback
    g.fillRect(0, 0, 1, 1) // theme tints are mostly transparent: over nothing, a white tint would read back as white
    g.fillStyle = value
    g.fillRect(0, 0, 1, 1)
    const [r, gr, b] = g.getImageData(0, 0, 1, 1).data
    return `#${[r, gr, b].map(n => n.toString(16).padStart(2, '0')).join('')}`
  } catch {
    return fallback
  }
}

/** `fitHome`: open on a view that shows the whole model whatever the pane's shape (cards keep their fixed framing). */
export function createStage(host: HTMLElement, background: string, { fitHome = false } = {}): Stage {
  const renderer = new WebGLRenderer({ antialias: true, alpha: false, preserveDrawingBuffer: true })
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2))
  renderer.outputColorSpace = SRGBColorSpace
  renderer.toneMapping = ACESFilmicToneMapping
  renderer.domElement.style.display = 'block'
  renderer.domElement.style.width = '100%'
  renderer.domElement.style.height = '100%'
  renderer.domElement.style.outline = 'none'
  host.appendChild(renderer.domElement)

  const scene = new Scene()
  scene.background = new Color(cssHex(background))
  const pmrem = new PMREMGenerator(renderer)
  const envTexture = pmrem.fromScene(new RoomEnvironment(), 0.04).texture
  scene.environment = envTexture
  scene.add(new AmbientLight(0xffffff, 0.25))
  const key = new DirectionalLight(0xffffff, 1.6)
  key.position.set(3, 5, 4)
  scene.add(key)

  const camera = new PerspectiveCamera(40, 1, 0.01, 1000)
  camera.position.set(2, 1.5, 2.5)
  const controls = new OrbitControls(camera, renderer.domElement)
  controls.enableDamping = true
  controls.autoRotateSpeed = 1.2

  const grid = new GridHelper(4, 16, 0x888888, 0x444444)
  ;(grid.material as Material).transparent = true
  ;(grid.material as Material).opacity = 0.35
  scene.add(grid)

  let model: Object3D | null = null
  let inspector: Inspector | null = null
  let surface: SurfaceMode = 'material'
  let wireframe = false
  let skeleton = false
  let speed = 1
  let modelRadius = 1
  /** The model as first framed. Saved views are measured against it, not the pose of the moment, so A → B → A lands where it began. */
  const framed = new Box3()
  let clips: AnimationClip[] = []
  let mixer: AnimationMixer | null = null
  let action: AnimationAction | null = null
  let playing = false
  let loop = true
  const clock = new Clock()
  let dirty = true
  let home = { pos: camera.position.clone(), target: new Vector3() }
  let frame = 0
  const fit = (box: Box3, dir: Vector3) => fitDistance(box, dir, camera.fov, camera.aspect, 1.12, fitHome ? 1.32 : 1.12)
  let disposed = false

  const resize = () => {
    if (!host.clientWidth || !host.clientHeight) {
      return // hidden (the asset list took the pane): keep the last shape, or the saved view would be measured against 1:1
    }
    const w = Math.max(1, host.clientWidth)
    const h = Math.max(1, host.clientHeight)
    renderer.setSize(w, h, false)
    camera.aspect = w / h
    camera.updateProjectionMatrix()
    dirty = true
  }
  const observer = new ResizeObserver(resize)
  observer.observe(host)
  resize()

  // Render on demand: a frame is drawn only when the camera moved (orbit, damping, auto-rotate) or
  // something visible changed, and never while the viewport is off-screen or the window hidden. A
  // dense Meshy mesh is ~1M triangles; drawing it 60x/s per idle card starves the renderer.
  let onScreen = true
  const invalidate = () => {
    dirty = true
  }
  const visibility = new IntersectionObserver(entries => {
    onScreen = entries.some(e => e.isIntersecting)
    dirty = true
  })
  visibility.observe(host)
  controls.addEventListener('change', invalidate)

  const tick = () => {
    if (disposed) {
      return
    }
    frame = requestAnimationFrame(tick)
    if (!onScreen || document.hidden) {
      return
    }
    const moved = controls.update()
    // A playing clip needs every frame; the clock is read each tick so a resume after pause or an
    // off-screen stretch does not jump the pose forward by the time spent away.
    const delta = clock.getDelta()
    const animating = playing && mixer !== null && action !== null
    if (animating) {
      mixer!.update(Math.min(delta, 0.1))
    }
    if (moved || dirty || animating) {
      dirty = false
      renderer.render(scene, camera)
    }
  }
  tick()

  const disposeModel = () => {
    if (!model) {
      return
    }
    // First: it puts the model's own materials back, which the walk below frees.
    inspector?.dispose()
    inspector = null
    mixer?.stopAllAction()
    if (mixer) {
      mixer.uncacheRoot(model)
    }
    mixer = null
    action = null
    clips = []
    playing = false
    scene.remove(model)
    model.traverse(node => {
      const mesh = node as Mesh
      if (!mesh.isMesh) {
        return
      }
      mesh.geometry?.dispose()
      for (const mat of Array.isArray(mesh.material) ? mesh.material : [mesh.material]) {
        for (const value of Object.values(mat ?? {})) {
          if (value && typeof value === 'object' && 'isTexture' in value) {
            ;(value as { dispose: () => void }).dispose()
          }
        }
        mat?.dispose()
      }
    })
    model = null
  }

  const frameModel = (root: Object3D) => {
    const box = new Box3().setFromObject(root)
    const size = box.getSize(new Vector3())
    const center = box.getCenter(new Vector3())
    // Sit the model on the grid, centred; scale the grid to the model's footprint.
    root.position.sub(new Vector3(center.x, box.min.y, center.z))
    const radius = Math.max(size.x, size.y, size.z) || 1
    modelRadius = radius
    framed.copy(box).translate(new Vector3(-center.x, -box.min.y, -center.z))
    grid.scale.setScalar(radius / 2)
    const dist = radius / (2 * Math.tan((camera.fov * Math.PI) / 360)) * 1.35
    const target = new Vector3(0, size.y / 2, 0)
    const homeDir = new Vector3(0.75, 0.45, 1).normalize()
    camera.near = radius / 100
    camera.far = radius * 100
    camera.position.copy(target).addScaledVector(homeDir, fitHome ? fit(box, homeDir) : dist)
    camera.updateProjectionMatrix()
    controls.target.copy(target)
    controls.update()
    home = { pos: camera.position.clone(), target: target.clone() }
    return size
  }

  const placeCamera = (position: Vector3, target: Vector3) => {
    // One undamped update drops the spin left over from a drag, which would otherwise carry the new view off.
    controls.enableDamping = false
    controls.update()
    camera.position.copy(position)
    controls.target.copy(target)
    controls.update()
    controls.enableDamping = true
    dirty = true
  }

  const fitFrom = (dir: Vector3) => {
    if (!inspector) {
      return
    }
    const box = inspector.bounds()
    if (box.isEmpty()) {
      return
    }
    const target = box.getCenter(new Vector3())
    placeCamera(dir.clone().normalize().multiplyScalar(fit(box, dir)).add(target), target)
  }

  const playClipAt = (index: number): number => {
    if (!mixer || index < 0 || index >= clips.length) {
      return -1
    }
    const next = mixer.clipAction(clips[index])
    if (next !== action) {
      action?.fadeOut(0.25)
      next.setLoop(loop ? LoopRepeat : LoopOnce, Infinity)
      next.clampWhenFinished = true
      next.reset().fadeIn(action ? 0.25 : 0).play()
      action = next
    }
    if (!loop && action.time >= action.getClip().duration) {
      action.reset().play()
    }
    action.paused = false
    playing = true
    clock.getDelta()
    dirty = true
    return index
  }

  return {
    async load(bytes, options) {
      const parsed = await parseModel(bytes, options)
      if (disposed) {
        throw new Error('viewer closed')
      }
      disposeModel()
      model = parsed.root
      scene.add(model)
      clips = parsed.clips
      if (clips.length) {
        mixer = new AnimationMixer(model)
        mixer.timeScale = speed
        // Play-once: hold the last pose and let the UI flip back to "paused".
        // Only the CURRENT clip ends playback: a clip fading out after a switch also fires `finished`.
        mixer.addEventListener('finished', (e: { action?: unknown }) => {
          if (e.action !== action) {
            return
          }
          playing = false
          dirty = true
        })
        // Frame on the first clip's first pose: a rig's bind pose can differ from its animated stance.
        playClipAt(0)
        mixer.update(0)
      }
      const size = frameModel(model)
      inspector = createInspector(model)
      dirty = true
      clock.getDelta()
      const stats: ModelStats = {
        triangles: 0,
        vertices: 0,
        meshes: 0,
        materials: 0,
        sizeMeters: [size.x, size.y, size.z],
        gridSquare: grid.scale.x * (4 / 16),
        animations: clips.map((c, i) => c.name || `Clip ${i + 1}`)
      }
      const mats = new Set<string>()
      model.traverse(node => {
        const mesh = node as Mesh
        if (!mesh.isMesh) {
          return
        }
        stats.meshes += 1
        const pos = mesh.geometry.getAttribute('position')
        stats.vertices += pos?.count ?? 0
        stats.triangles += mesh.geometry.index ? mesh.geometry.index.count / 3 : (pos?.count ?? 0) / 3
        for (const m of Array.isArray(mesh.material) ? mesh.material : [mesh.material]) {
          mats.add(m.uuid)
        }
      })
      stats.materials = mats.size
      inspector.setSurface(surface, wireframe)
      inspector.setSkeleton(skeleton)
      return stats
    },
    setAutoRotate(on) {
      controls.autoRotate = on
      dirty = true
    },
    setWireframe(on) {
      wireframe = on
      inspector?.setSurface(surface, wireframe)
      dirty = true
    },
    setSurface(mode) {
      surface = mode
      inspector?.setSurface(surface, wireframe)
      dirty = true
    },
    setSkeleton(on) {
      skeleton = on
      inspector?.setSkeleton(on)
      dirty = true
    },
    setGrid(on) {
      grid.visible = on
      dirty = true
    },
    resetView() {
      placeCamera(home.pos, home.target)
    },
    viewFrom(preset) {
      const row = CAMERA_PRESETS.find(p => p.id === preset)
      if (row) {
        fitFrom(new Vector3(...row.dir))
      }
    },
    frame() {
      fitFrom(camera.position.clone().sub(controls.target))
    },
    cameraView() {
      if (!inspector) {
        return null
      }
      const offset = camera.position.clone().sub(controls.target)
      return {
        dir: offset.clone().normalize().toArray(),
        zoom: offset.length() / fit(framed, offset),
        pan: controls.target.clone().sub(framed.getCenter(new Vector3())).divideScalar(modelRadius).toArray()
      }
    },
    setCameraView(view) {
      if (!inspector) {
        return
      }
      const dir = new Vector3(...view.dir)
      const target = new Vector3(...view.pan).multiplyScalar(modelRadius).add(framed.getCenter(new Vector3()))
      placeCamera(target.clone().addScaledVector(dir, view.zoom * fit(framed, dir)), target)
    },
    details() {
      dirty = true // an image that finished decoding since the last frame shows now
      return inspector ? inspector.details(clips) : null
    },
    setSpeed(value) {
      speed = value
      if (mixer) {
        mixer.timeScale = value
      }
    },
    listClips() {
      return clips.map((c, i) => c.name || `Clip ${i + 1}`)
    },
    playClip(clip) {
      const index = typeof clip === 'number' ? clip : clips.findIndex((c, i) => (c.name || `Clip ${i + 1}`) === clip)
      return playClipAt(index)
    },
    setPlaying(on) {
      if (!action) {
        return
      }
      if (on && !loop && action.time >= action.getClip().duration - 1e-3) {
        action.reset().play()  // a finished play-once clip restarts from the top
      }
      playing = on
      action.paused = !on
      action.enabled = true
      clock.getDelta()
      dirty = true
    },
    setLoop(on) {
      loop = on
      if (action) {
        action.setLoop(on ? LoopRepeat : LoopOnce, Infinity)
        action.clampWhenFinished = true
      }
    },
    seek(seconds) {
      if (!action || !mixer) {
        return
      }
      const duration = action.getClip().duration
      // Stop everything (ends a crossfade; stop() rewinds), then place this clip at full weight.
      mixer.stopAllAction()
      action.play()
      // At exactly its end a looping clip wraps to its first pose; stop just short so the last pose can be inspected.
      action.time = Math.max(0, Math.min(loop ? duration - 1e-4 : duration, seconds))
      action.setEffectiveWeight(1)
      action.paused = !playing
      mixer.update(0)
      dirty = true
    },
    clipState() {
      return action
        ? { time: action.time, duration: action.getClip().duration, playing }
        : { time: 0, duration: 0, playing: false }
    },
    snapshot() {
      renderer.render(scene, camera)
      return renderer.domElement.toDataURL('image/png')
    },
    dispose() {
      disposed = true
      cancelAnimationFrame(frame)
      observer.disconnect()
      visibility.disconnect()
      controls.removeEventListener('change', invalidate)
      controls.dispose()
      disposeModel()
      envTexture.dispose()
      pmrem.dispose()
      renderer.dispose()
      renderer.forceContextLoss()
      renderer.domElement.remove()
    }
  }
}

export function dataUrlToBuffer(dataUrl: string): ArrayBuffer {
  const comma = dataUrl.indexOf(',')
  const bin = atob(dataUrl.slice(comma + 1))
  const out = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i += 1) {
    out[i] = bin.charCodeAt(i)
  }
  return out.buffer
}
