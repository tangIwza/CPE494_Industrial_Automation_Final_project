import {
  BufferGeometry, DoubleSide, Float32BufferAttribute, Group, Mesh, MeshStandardMaterial, SphereGeometry,
} from 'three';

// The knot touches the nozzle at local Y=0 and rests on the lid at Y=-BOW_HEIGHT.
// Its dimensions are a visual estimate; the taught P15 fixes the pickup contact.
export const BOW_HEIGHT = .008;

export function makeBow() {
  const bow = new Group();
  bow.name = 'RibbonBow';
  const ribbon = new MeshStandardMaterial({ color: 0xc93f79, roughness: .55, side: DoubleSide });
  const knot = new Mesh(new SphereGeometry(1, 14, 10), ribbon);
  knot.name = 'BowKnot';
  knot.position.y = -BOW_HEIGHT / 2;
  knot.scale.set(.0045, BOW_HEIGHT / 2, .0038);
  bow.add(knot);

  // Fold one strip back to the knot on each side, widening towards its outer edge.
  for (const side of [-1, 1]) {
    const vertices: number[] = [];
    const triangles: number[] = [];
    const segments = 24;
    for (let i = 0; i <= segments; i++) {
      const angle = 2 * Math.PI * i / segments;
      const reach = (1 - Math.cos(angle)) / 2;
      const x = side * (.0018 + .017 * reach);
      const y = -BOW_HEIGHT / 2 + .0033 * Math.sin(angle);
      const z = .002 * reach + .0025 * Math.sin(angle);
      const halfWidth = .0014 + .0035 * reach;
      vertices.push(x, y, z - halfWidth, x, y, z + halfWidth);
      if (i > 0) {
        const j = 2 * i;
        triangles.push(j - 2, j - 1, j, j - 1, j + 1, j);
      }
    }
    const folds = new BufferGeometry();
    folds.setAttribute('position', new Float32BufferAttribute(vertices, 3));
    folds.setIndex(triangles);
    folds.computeVertexNormals();
    bow.add(new Mesh(folds, ribbon));
  }
  return bow;
}
