// Inspection modes on real three.js objects (no renderer): what is swapped comes back, overlays follow the rig, and
// camera fits hold the whole model.
import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
  AnimationClip, Bone, Box3, BoxGeometry, DataTexture, Mesh, MeshStandardMaterial, PerspectiveCamera, Scene, Skeleton,
  SkinnedMesh, Uint16BufferAttribute, Float32BufferAttribute, Vector3
} from 'three'

import { CAMERA_PRESETS, createInspector, fitDistance } from '../src/inspect.ts'

function rig() {
  const scene = new Scene()
  const geometry = new BoxGeometry(1, 2, 1)
  const n = geometry.getAttribute('position').count
  geometry.setAttribute('skinIndex', new Uint16BufferAttribute(Array.from({ length: n }, () => [1, 0, 0, 0]).flat(), 4))
  geometry.setAttribute('skinWeight', new Float32BufferAttribute(Array.from({ length: n }, () => [1, 0, 0, 0]).flat(), 4))
  const map = new DataTexture(new Uint8Array(4 * 8 * 4), 8, 4)
  const material = new MeshStandardMaterial({ map, roughnessMap: map })
  const mesh = new SkinnedMesh(geometry, material)
  const [root, tip] = [new Bone(), new Bone()]
  tip.position.y = 1
  root.add(tip)
  mesh.add(root)
  mesh.updateMatrixWorld(true)
  mesh.bind(new Skeleton([root, tip]))
  const prop = new Mesh(new BoxGeometry(1, 1, 1), [material, new MeshStandardMaterial({ wireframe: true })])
  const model = new Scene()
  model.add(mesh, prop)
  scene.add(model)
  return { scene, model, mesh, prop, tip, material }
}

const count = root => {
  let n = 0
  root.traverse(() => (n += 1))
  return n
}

test('every mode gives back the very same materials, settings and scene', () => {
  const { scene, model, mesh, prop, material } = rig()
  const before = { mesh: mesh.material, prop: prop.material, nodes: count(scene) }
  const inspector = createInspector(model)
  for (const mode of ['clay', 'normals', 'xray']) {
    inspector.setSurface(mode, true)
    assert.notEqual(mesh.material, material)
    assert.equal(prop.material.length, 2) // one per slot: geometry groups keep drawing
    assert.equal(material.wireframe, false) // edges are an overlay here, not a change to the model's material
  }
  inspector.setSurface('material', true)
  assert.equal(material.wireframe, true)
  inspector.setSkeleton(true)
  inspector.dispose()
  assert.equal(mesh.material, before.mesh)
  assert.equal(prop.material, before.prop)
  assert.equal(material.wireframe, false)
  assert.equal(prop.material[1].wireframe, true) // authored that way
  assert.equal(count(scene), before.nodes)
})

test('edges and skeleton follow the pose, and bounds are of the pose shown', () => {
  const { scene, model, mesh, tip } = rig()
  const inspector = createInspector(model)
  const rest = inspector.bounds()
  inspector.setSurface('clay', true)
  assert.equal(inspector.setSkeleton(true), true)
  const edge = mesh.children.find(c => c.isSkinnedMesh)
  assert.equal(edge.skeleton, mesh.skeleton)
  tip.position.x = 3
  scene.updateMatrixWorld(true)
  const joints = scene.children.find(c => c.isSkeletonHelper).geometry.getAttribute('position')
  assert.equal(joints.getX(0), 3)
  assert.ok(Math.abs(inspector.bounds().max.x - rest.max.x - 3) < 1e-6)
})

test('details describe the file, not the mode on screen', () => {
  const { model } = rig()
  const inspector = createInspector(model)
  const clips = [new AnimationClip('Walk', 1.5, [])]
  const before = inspector.details(clips)
  inspector.setSurface('clay', true)
  assert.deepEqual(inspector.details(clips), before)
  assert.deepEqual(before.textures, [{ use: 'Base color + Roughness', width: 8, height: 4 }])
  assert.equal(before.joints, 2)
  assert.equal(before.drawCalls, 7) // one skinned mesh + a box with six material groups
  assert.deepEqual(before.clips, [{ name: 'Walk', seconds: 1.5 }])
})

test('a model without a rig draws no skeleton', () => {
  const scene = new Scene()
  const mesh = new Mesh(new BoxGeometry(), new MeshStandardMaterial())
  scene.add(mesh)
  assert.equal(createInspector(mesh).setSkeleton(true), false)
  assert.equal(scene.children.length, 1)
})

test('every camera preset shows the whole model in wide, square and narrow panes', () => {
  const box = new Box3(new Vector3(-3, 0, -0.5), new Vector3(3, 1, 4))
  for (const aspect of [2.4, 1, 0.4]) {
    for (const { id, dir } of CAMERA_PRESETS) {
      const camera = new PerspectiveCamera(40, aspect, 0.01, 1000)
      const way = new Vector3(...dir)
      const center = box.getCenter(new Vector3())
      if (Math.abs(way.y) === 1) {
        camera.up.set(0, 0, -way.y)
      }
      camera.position.copy(center).addScaledVector(way, fitDistance(box, way, 40, aspect))
      camera.lookAt(center)
      camera.updateMatrixWorld(true)
      let widest = 0
      for (let i = 0; i < 8; i += 1) {
        const p = new Vector3(i & 1 ? 3 : -3, i & 2 ? 1 : 0, i & 4 ? 4 : -0.5).project(camera)
        widest = Math.max(widest, Math.abs(p.x), Math.abs(p.y))
      }
      assert.ok(widest <= 1 && widest > 0.7, `${id} at ${aspect}: ${widest}`)
    }
  }
})
