/**
 * Inspection helpers for the loaded model: surface modes, the edge and skeleton overlays, camera framing and the
 * facts the Details panel lists. three.js objects only, no renderer, so node tests drive them on real geometry.
 *
 * The model's own materials are never edited to draw a mode: each mesh's material is swapped for a shared
 * inspection material and put back as the very same object.
 */

import {
  type AnimationClip,
  type Bone,
  Box3,
  Color,
  DoubleSide,
  type Material,
  type Mesh,
  MeshBasicMaterial,
  Mesh as MeshObject,
  MeshNormalMaterial,
  MeshStandardMaterial,
  type Object3D,
  Points,
  PointsMaterial,
  ShaderMaterial,
  type Side,
  SkeletonHelper,
  type SkinnedMesh,
  SkinnedMesh as SkinnedMeshObject,
  type Texture,
  Vector3
} from 'three'

export type SurfaceMode = 'clay' | 'material' | 'normals' | 'xray'

export const SURFACE_MODES: ReadonlyArray<{ id: SurfaceMode; label: string; hint: string }> = [
  { id: 'material', label: 'Material', hint: "The model's own textures and materials" },
  { id: 'clay', label: 'Clay', hint: 'Plain grey surface: judge the shape without its textures' },
  { id: 'normals', label: 'Normals', hint: 'Colour by surface direction: hard edges, seams and dents stand out' },
  { id: 'xray', label: 'X-ray', hint: 'See through the surface to inner and hidden parts' }
]

export type CameraPreset = 'back' | 'bottom' | 'front' | 'left' | 'right' | 'top'

/** Direction from the model to the camera. glTF models face +Z, so "Left" is the model's own left side (+X). */
export const CAMERA_PRESETS: ReadonlyArray<{ id: CameraPreset; label: string; dir: readonly [number, number, number] }> = [
  { id: 'front', label: 'Front', dir: [0, 0, 1] },
  { id: 'back', label: 'Back', dir: [0, 0, -1] },
  { id: 'left', label: 'Left', dir: [1, 0, 0] },
  { id: 'right', label: 'Right', dir: [-1, 0, 0] },
  { id: 'top', label: 'Top', dir: [0, 1, 0] },
  { id: 'bottom', label: 'Bottom', dir: [0, -1, 0] }
]

const materialsOf = (mesh: Mesh): Material[] => (Array.isArray(mesh.material) ? mesh.material : [mesh.material])

const meshesOf = (root: Object3D): Mesh[] => {
  const out: Mesh[] = []
  root.traverse(node => {
    if ((node as Mesh).isMesh) {
      out.push(node as Mesh)
    }
  })
  return out
}

/** Edge-on surfaces glow and face-on ones fade, so nested parts stay readable. Uses three's own skinning and morph
 *  chunks, so a playing rig deforms here exactly as it does with its own material. */
function xrayMaterial(flat: boolean): ShaderMaterial {
  return new ShaderMaterial({
    defines: flat ? { FLAT_FACES: '' } : {},
    depthWrite: false,
    side: DoubleSide,
    transparent: true,
    uniforms: { tint: { value: new Color(0x3d8bfd) } },
    vertexShader: `
      #include <common>
      #include <morphtarget_pars_vertex>
      #include <skinning_pars_vertex>
      varying vec3 vToEye;
      varying vec3 vNormalView;
      void main() {
        #include <beginnormal_vertex>
        #include <morphinstance_vertex>
        #include <morphnormal_vertex>
        #include <skinbase_vertex>
        #include <skinnormal_vertex>
        #include <defaultnormal_vertex>
        vNormalView = transformedNormal;
        #include <begin_vertex>
        #include <morphtarget_vertex>
        #include <skinning_vertex>
        #include <project_vertex>
        vToEye = -mvPosition.xyz;
      }`,
    fragmentShader: `
      uniform vec3 tint;
      varying vec3 vToEye;
      varying vec3 vNormalView;
      void main() {
        #ifdef FLAT_FACES
          vec3 n = normalize(cross(dFdx(vToEye), dFdy(vToEye)));
        #else
          vec3 n = normalize(vNormalView);
        #endif
        float rim = 1.0 - abs(dot(n, normalize(vToEye)));
        gl_FragColor = vec4(tint, mix(0.12, 0.9, rim * rim));
        #include <colorspace_fragment>
      }`
  })
}

export interface Inspector {
  /** `wireframe` over Material is see-through (the model's own materials); over the other modes it draws edges on the solid surface. */
  setSurface: (mode: SurfaceMode, wireframe: boolean) => void
  /** Draw the rig's bones and joints over the model. Returns false when there is no rig to draw. */
  setSkeleton: (on: boolean) => boolean
  /** World bounds in the pose shown now (a rig's resting bounds are cached by three.js and go stale as it moves). */
  bounds: () => Box3
  /** Facts for the Details panel, read from the model's own meshes and materials whatever mode is shown. */
  details: (clips: readonly AnimationClip[]) => ModelDetails
  /** Puts every original material back and frees what this created. */
  dispose: () => void
}

export function createInspector(root: Object3D): Inspector {
  const meshes = meshesOf(root)
  const originals = new Map<Mesh, Material | Material[]>(meshes.map(mesh => [mesh, mesh.material]))
  const ownWireframe = new Map<Material, boolean>()
  for (const mesh of meshes) {
    for (const m of materialsOf(mesh)) {
      ownWireframe.set(m, (m as Material & { wireframe?: boolean }).wireframe === true)
    }
  }
  const made = new Map<string, Material>()
  const edges: Mesh[] = []
  let bones: null | { helper: SkeletonHelper; joints: Points } = null

  const surface = (mode: Exclude<SurfaceMode, 'material'>, side: Side, flat: boolean): Material => {
    const key = `${mode}:${mode === 'xray' ? '' : side}:${flat}`
    let material = made.get(key)
    if (!material) {
      // Pushed back a little so edges drawn on the same triangles are not half hidden by them.
      const solid = { flatShading: flat, polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1, side }
      material =
        mode === 'clay'
          ? new MeshStandardMaterial({ ...solid, color: 0x8f8a84, metalness: 0, roughness: 0.85 })
          : mode === 'normals'
            ? new MeshNormalMaterial(solid)
            : xrayMaterial(flat)
      made.set(key, material)
    }
    return material
  }

  const clearEdges = () => {
    for (const edge of edges.splice(0)) {
      edge.removeFromParent()
    }
  }

  const drawEdges = (mode: SurfaceMode) => {
    const key = `edges:${mode === 'xray'}`
    let material = made.get(key)
    if (!material) {
      // Dark lines on a solid surface; the x-ray has none to stand out from, so it gets its own colour.
      material = new MeshBasicMaterial({ color: mode === 'xray' ? 0x5b9dff : 0x101114, opacity: 0.55, transparent: true, wireframe: true })
      made.set(key, material)
    }
    for (const mesh of meshes) {
      const skinned = mesh as SkinnedMesh
      if ((mesh as { isInstancedMesh?: boolean }).isInstancedMesh) {
        continue // a plain copy would draw one instance at the origin
      }
      let edge: Mesh
      if (skinned.isSkinnedMesh) {
        const copy = new SkinnedMeshObject(mesh.geometry, material)
        copy.bindMode = skinned.bindMode
        copy.bind(skinned.skeleton, skinned.bindMatrix)
        edge = copy
      } else {
        edge = new MeshObject(mesh.geometry, material)
      }
      // The same array, not a copy: morph animation drives both.
      edge.morphTargetInfluences = mesh.morphTargetInfluences
      edge.frustumCulled = false
      mesh.add(edge)
      edges.push(edge)
    }
  }

  const clearSkeleton = () => {
    if (!bones) {
      return
    }
    bones.helper.removeFromParent()
    ;(bones.joints.material as Material).dispose()
    bones.helper.dispose()
    bones = null
  }

  const setSurface = (mode: SurfaceMode, wireframe: boolean) => {
    clearEdges()
    for (const [mesh, original] of originals) {
      const swap = (m: Material) =>
        mode === 'material' ? m : surface(mode, m.side, !mesh.geometry.getAttribute('normal') || (m as { flatShading?: boolean }).flatShading === true)
      mesh.material = mode === 'material' ? original : Array.isArray(original) ? original.map(swap) : swap(original)
    }
    for (const [material, own] of ownWireframe) {
      if ('wireframe' in material) {
        ;(material as Material & { wireframe: boolean }).wireframe = own || (wireframe && mode === 'material')
      }
    }
    if (wireframe && mode !== 'material') {
      drawEdges(mode)
    }
  }

  return {
    setSurface,
    setSkeleton(on) {
      clearSkeleton()
      if (!on || !root.parent || !meshes.some(m => (m as SkinnedMesh).isSkinnedMesh)) {
        return false
      }
      const helper = new SkeletonHelper(root)
      if (!helper.bones.length) {
        helper.dispose()
        return false
      }
      helper.setColors(new Color(0xffb020), new Color(0xff5c33))
      helper.renderOrder = 10
      helper.frustumCulled = false
      // The helper rewrites one vertex pair per bone each frame; drawing the same vertices as dots marks the joints.
      const joints = new Points(
        helper.geometry,
        new PointsMaterial({ color: 0xffd27a, depthTest: false, depthWrite: false, size: 5, sizeAttenuation: false, toneMapped: false, transparent: true })
      )
      joints.renderOrder = 11
      joints.frustumCulled = false
      helper.add(joints)
      // Beside the model, after it: three updates world matrices in order, so bones are posed before they are drawn.
      root.parent.add(helper)
      bones = { helper, joints }
      return true
    },
    bounds() {
      root.updateWorldMatrix(true, true)
      const box = new Box3()
      const part = new Box3()
      for (const mesh of meshes) {
        const skinned = mesh as SkinnedMesh
        if (skinned.isSkinnedMesh) {
          skinned.skeleton.update()
          skinned.computeBoundingBox()
          part.copy(skinned.boundingBox!)
        } else {
          if (!mesh.geometry.boundingBox) {
            mesh.geometry.computeBoundingBox()
          }
          part.copy(mesh.geometry.boundingBox!)
        }
        box.union(part.applyMatrix4(mesh.matrixWorld))
      }
      return box
    },
    details: clips => modelDetails(originals, clips),
    dispose() {
      setSurface('material', false)
      clearSkeleton()
      made.forEach(m => m.dispose())
      made.clear()
    }
  }
}

/** Distance from the box centre at which all of `box` fits a perspective view looking along `-dir`. The margins are
 *  spare room across and up; the gallery viewer asks for more of the latter, for its toolbar and timeline. */
export function fitDistance(box: Box3, dir: Vector3, fovDegrees: number, aspect: number, marginX = 1.12, marginY = 1.12): number {
  const back = dir.clone().normalize()
  const worldUp = Math.abs(back.y) > 0.999 ? new Vector3(0, 0, -Math.sign(back.y)) : new Vector3(0, 1, 0)
  const right = new Vector3().crossVectors(worldUp, back).normalize()
  const up = new Vector3().crossVectors(back, right)
  const tanV = Math.tan((fovDegrees * Math.PI) / 360)
  const tanH = tanV * aspect
  const center = box.getCenter(new Vector3())
  let distance = 0
  for (let i = 0; i < 8; i += 1) {
    const corner = new Vector3(i & 1 ? box.max.x : box.min.x, i & 2 ? box.max.y : box.min.y, i & 4 ? box.max.z : box.min.z).sub(center)
    const across = Math.max((Math.abs(corner.dot(right)) / tanH) * marginX, (Math.abs(corner.dot(up)) / tanV) * marginY)
    distance = Math.max(distance, across + corner.dot(back))
  }
  return distance || 1
}

const SLOTS: ReadonlyArray<[string, string]> = [
  ['map', 'Base color'],
  ['normalMap', 'Normal'],
  ['metalnessMap', 'Metalness'],
  ['roughnessMap', 'Roughness'],
  ['emissiveMap', 'Emissive'],
  ['aoMap', 'Occlusion'],
  ['alphaMap', 'Alpha'],
  ['specularMap', 'Specular'],
  ['bumpMap', 'Bump']
]

export interface TextureFact {
  /** What the material uses it for; one packed image can serve several (`Metalness + Roughness`). */
  use: string
  /** 0 while the image is still decoding. */
  width: number
  height: number
}

export interface ModelDetails {
  /** Material slots drawn, summed over meshes: what a game engine pays per frame before batching. */
  drawCalls: number
  uvs: 'all' | 'none' | 'some'
  textures: TextureFact[]
  /** Uncompressed RGBA with mipmaps, the usual upper bound for texture memory. */
  textureBytes: number
  joints: number
  skinnedMeshes: number
  morphTargets: number
  clips: Array<{ name: string; seconds: number }>
}

function modelDetails(parts: ReadonlyMap<Mesh, Material | Material[]>, clips: readonly AnimationClip[]): ModelDetails {
  const bones = new Set<Bone>()
  const images = new Map<unknown, { fact: TextureFact; uses: Set<string> }>()
  const seen = new Set<Material>()
  let withUv = 0
  let drawCalls = 0
  let skinnedMeshes = 0
  let morphTargets = 0
  for (const [mesh, own] of parts) {
    drawCalls += Array.isArray(own) ? Math.max(1, mesh.geometry.groups.length) : 1
    withUv += mesh.geometry.getAttribute('uv') ? 1 : 0
    morphTargets += mesh.geometry.morphAttributes.position?.length ?? 0
    if ((mesh as SkinnedMesh).isSkinnedMesh) {
      skinnedMeshes += 1
      ;(mesh as SkinnedMesh).skeleton.bones.forEach(b => bones.add(b))
    }
    for (const material of Array.isArray(own) ? own : [own]) {
      if (seen.has(material)) {
        continue
      }
      seen.add(material)
      for (const [slot, use] of SLOTS) {
        const texture = (material as unknown as Record<string, Texture | null | undefined>)[slot]
        if (!texture?.isTexture) {
          continue
        }
        const image = texture.image as null | undefined | { width?: number; height?: number }
        const row = images.get(texture.source) ?? { fact: { use, width: image?.width ?? 0, height: image?.height ?? 0 }, uses: new Set<string>() }
        row.uses.add(use)
        images.set(texture.source, row)
      }
    }
  }
  const textures = [...images.values()].map(({ fact, uses }) => ({ ...fact, use: [...uses].join(' + ') }))
  return {
    drawCalls,
    uvs: withUv === 0 ? 'none' : withUv === parts.size ? 'all' : 'some',
    textures,
    textureBytes: Math.round(textures.reduce((sum, t) => sum + (t.width * t.height * 4 * 4) / 3, 0)),
    joints: bones.size,
    skinnedMeshes,
    morphTargets,
    clips: clips.map((c, i) => ({ name: c.name || `Clip ${i + 1}`, seconds: c.duration }))
  }
}
