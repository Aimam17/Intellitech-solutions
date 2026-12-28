// FloorFlow 3D room viewer: reads the room model glTF the API produces (embedded buffer) and shows it with orbit
// controls. Floors get a procedural plank texture tinted with the selected product's color; UV units are one plank
// length, so planks appear at the product's real scale. Illustrative: confirm finishes with physical samples.
import * as THREE from './three.module.min.js';
import { OrbitControls } from './OrbitControls.js';

const COMPONENT = { 5126: Float32Array, 5125: Uint32Array, 5123: Uint16Array };
const SIZE = { SCALAR: 1, VEC2: 2, VEC3: 3 };

function accessor(gltf, bin, i) {
  const a = gltf.accessors[i], v = gltf.bufferViews[a.bufferView];
  const T = COMPONENT[a.componentType];
  return new T(bin, (v.byteOffset || 0) + (a.byteOffset || 0), a.count * SIZE[a.type]);
}

function plankTexture() {
  const c = document.createElement('canvas'); c.width = 512; c.height = 512;
  const g = c.getContext('2d'); g.fillStyle = '#fff'; g.fillRect(0, 0, 512, 512);
  const rows = 8, h = 512 / rows;
  for (let r = 0; r < rows; r++) {
    const shade = 225 + ((r * 37) % 30);
    g.fillStyle = `rgb(${shade},${shade},${shade})`; g.fillRect(0, r * h + 1, 512, h - 2);
    g.fillStyle = 'rgba(0,0,0,.35)'; g.fillRect(((r * 197) % 512), r * h, 2, h);
  }
  const t = new THREE.CanvasTexture(c); t.wrapS = t.wrapT = THREE.RepeatWrapping; t.colorSpace = THREE.SRGBColorSpace;
  return t;
}

export async function mountViewer(el, url, headers = {}) {
  const r = await fetch(url, { headers });
  if (!r.ok) throw new Error(`model: ${r.status}`);
  const gltf = await r.json();
  const b64 = atob(gltf.buffers[0].uri.split(',', 2)[1]);  // decoded here: the page's CSP allows no data: fetches
  const bin = Uint8Array.from(b64, ch => ch.charCodeAt(0)).buffer;
  const scene = new THREE.Scene(); scene.background = new THREE.Color(0xf3f4f6);
  scene.add(new THREE.HemisphereLight(0xffffff, 0x8a8070, 1.6));
  const sun = new THREE.DirectionalLight(0xffffff, 1.4); sun.position.set(6, 12, 4); scene.add(sun);
  const tex = plankTexture();
  const mats = gltf.materials.map(m => {
    const [cr, cg, cb] = m.pbrMetallicRoughness.baseColorFactor;
    const floor = m.name.startsWith('floor');
    return new THREE.MeshStandardMaterial({ color: new THREE.Color(cr, cg, cb), roughness: m.pbrMetallicRoughness.roughnessFactor ?? 0.8,
      map: floor ? tex : null, side: floor ? THREE.FrontSide : THREE.DoubleSide, transparent: !floor, opacity: floor ? 1 : 0.55 });
  });
  const group = new THREE.Group();
  for (const node of gltf.nodes) {
    for (const p of gltf.meshes[node.mesh].primitives) {
      const geo = new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.BufferAttribute(accessor(gltf, bin, p.attributes.POSITION), 3));
      geo.setAttribute('normal', new THREE.BufferAttribute(accessor(gltf, bin, p.attributes.NORMAL), 3));
      if (p.attributes.TEXCOORD_0 != null) geo.setAttribute('uv', new THREE.BufferAttribute(accessor(gltf, bin, p.attributes.TEXCOORD_0), 2));
      geo.setIndex(new THREE.BufferAttribute(accessor(gltf, bin, p.indices), 1));
      const mesh = new THREE.Mesh(geo, mats[p.material]); mesh.name = node.name; group.add(mesh);
    }
  }
  scene.add(group);
  const box = new THREE.Box3().setFromObject(group), center = box.getCenter(new THREE.Vector3()), size = box.getSize(new THREE.Vector3());
  const camera = new THREE.PerspectiveCamera(50, el.clientWidth / Math.max(1, el.clientHeight), 0.05, 500);
  camera.position.set(center.x + size.x * 0.6, Math.max(size.x, size.z) * 1.1, center.z + size.z * 1.2);
  const renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true });
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio)); renderer.setSize(el.clientWidth, el.clientHeight);
  el.replaceChildren(renderer.domElement);
  const controls = new OrbitControls(camera, renderer.domElement); controls.target.copy(center); controls.update();
  const draw = () => renderer.render(scene, camera);
  controls.addEventListener('change', draw);
  new ResizeObserver(() => { camera.aspect = el.clientWidth / Math.max(1, el.clientHeight); camera.updateProjectionMatrix();
    renderer.setSize(el.clientWidth, el.clientHeight); draw(); }).observe(el);
  draw();
  return { dispose: () => { renderer.dispose(); controls.dispose(); } };
}
