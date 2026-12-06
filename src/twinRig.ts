import { Box3, Object3D, Vector3 } from 'three';
import { BOW_HEIGHT } from './twinBow.ts';

// The root of the MG400 User 0 frame is at the yaw centre and shoulder
// reference height. In the station STEP, robot +X is +Z and robot +Y is +X.
const USER_ORIGIN = new Vector3(-0.135, 0.275, -0.164);
const DEG = Math.PI / 180;

export function robotPointToWorld(pose: readonly number[]) {
  return new Vector3(pose[1], pose[2], pose[0]).multiplyScalar(0.001).add(USER_ORIGIN);
}

// Cells are numbered by their taught location in the station's pickup grid.
const CELLS = ['R1C1', 'R1C2', 'R1C3', 'R2C2', 'R2C1', 'R3C1', 'R3C2', 'R3C3', 'R4C1'];
const NOZZLE_LENGTH = 0.048;
const PICK_DESCENT = 0.010;
const PIECE_HALF_HEIGHT = 0.005;

export function buildTwinRig(scene: Object3D) {
  const find = (name: string) => {
    const part = scene.getObjectByName(name);
    if (!part) throw new Error('โมเดลสถานีขาดชิ้นส่วน ' + name);
    return part;
  };
  const yaw = find('J1_Yaw');
  const shoulder = find('J2_Shoulder');
  const rear = find('ShoulderParallel');
  const elbow = find('J3_Elbow');
  const cheek = find('ElbowLevel');
  const forearm = find('ForearmParallel');
  const crank = find('LowerCrank');
  const tie = find('VerticalTie');
  const level = find('WristLevel');
  const wrist = find('J4_Wrist');
  const nozzleTip = find('NozzleTip');
  // The STEP's outer pressing face points along robot +X at R=0. On this
  // station it faces +X during the P11→P12 closing stroke, taught at R=-119°.
  // Clock only the bolted-on paddle about its flange; the nozzle stays on J4.
  find('Part1').rotation.y = 119 * DEG;
  const tray = find('TrayFrame');
  const beltFrame = find('BeltFrame');
  const cover = find('Equipment-Cover');
  const coverBounds = new Box3().setFromObject(cover);
  const coverRestY = cover.position.y;
  const coverRestScale = cover.scale.y;
  let bowContact: Vector3 | null = null;
  let bowHeading = 0;
  const pieces = new Map(CELLS.map((name, index) => ['P' + (index + 1), find(name)] as const));
  const seats = [...pieces].map(([point, part]) => ({ point, center: part.position.clone() }));
  const belt = { startX: -0.239, endX: 0.259, surfaceY: 0.147, centerZ: 0.150 };

  function registerBow(pose: readonly number[] | null | undefined) {
    cover.scale.y = coverRestScale;
    cover.position.y = coverRestY;
    bowContact = null;
    if (!pose || pose.length !== 4 || !pose.every(Number.isFinite)) return;
    bowContact = robotPointToWorld(pose);
    bowContact.y -= NOZZLE_LENGTH;
    bowHeading = pose[3] * DEG;

    // The station's electrical enclosure already surrounds the hardware P15 in plan.
    // Calibrate its lid height around its deck mounting plane. A P15 taught elsewhere
    // still gets a bow at that pickup, while the cabinet stays at its CAD position.
    const insideLid = bowContact.x >= coverBounds.min.x && bowContact.x <= coverBounds.max.x
      && bowContact.z >= coverBounds.min.z && bowContact.z <= coverBounds.max.z;
    const lidHeight = bowContact.y - BOW_HEIGHT - coverBounds.min.y;
    if (insideLid && lidHeight > 0) {
      const relativeHeight = lidHeight / (coverBounds.max.y - coverBounds.min.y);
      cover.scale.y *= relativeHeight;
      cover.position.y += (coverBounds.min.y - coverRestY) * (1 - relativeHeight);
    }
  }

  function placeBow(bow: Object3D, location: 'P15' | 'tool' | 'unknown') {
    bow.visible = location === 'tool' || (location === 'P15' && bowContact !== null);
    if (location === 'tool') {
      nozzleTip.getWorldPosition(bow.position);
      wrist.getWorldQuaternion(bow.quaternion);
    } else if (location === 'P15' && bowContact) {
      bow.position.copy(bowContact);
      bow.rotation.set(0, bowHeading, 0);
    }
  }

  function setJoints(angles: readonly number[]) {
    if (angles.length !== 4 || !angles.every(Number.isFinite)) return;
    const j2 = angles[1] * DEG;
    const j3 = angles[2] * DEG;
    yaw.rotation.y = angles[0] * DEG;
    shoulder.rotation.x = rear.rotation.x = j2;
    elbow.rotation.x = j3 - j2;
    cheek.rotation.x = -j2;
    forearm.rotation.x = crank.rotation.x = j3;
    tie.rotation.x = j2 - j3;
    level.rotation.x = -j3;
    wrist.rotation.y = angles[3] * DEG;
  }

  function alignTray(points: Record<string, readonly number[] | null>) {
    // The training-station CAD gives approximate fixture placements. Fit a
    // single rigid transform to the taught pickup grid; retain the CAD pitch,
    // plate geometry and relative placement of the nine workpieces.
    const samples = seats.flatMap(({point, center}) => {
      const pose = points[point];
      if (!pose || pose.length < 3 || !pose.every(Number.isFinite)) return [];
      const target = robotPointToWorld(pose);
      target.y -= PICK_DESCENT + NOZZLE_LENGTH + PIECE_HALF_HEIGHT;
      return [{center, target}];
    });
    tray.position.set(0, 0, 0);
    tray.rotation.y = 0;
    if (samples.length) {
      const sourceMean = new Vector3();
      const targetMean = new Vector3();
      samples.forEach(({center,target}) => { sourceMean.add(center); targetMean.add(target); });
      sourceMean.divideScalar(samples.length);
      targetMean.divideScalar(samples.length);
      let dot = 0;
      let cross = 0;
      for (const {center,target} of samples) {
        const x = center.x-sourceMean.x, z = center.z-sourceMean.z;
        const tx = target.x-targetMean.x, tz = target.z-targetMean.z;
        dot += x*tx + z*tz;
        cross += z*tx - x*tz;
      }
      tray.rotation.y = Math.atan2(cross, dot);
      sourceMean.applyQuaternion(tray.quaternion);
      tray.position.subVectors(targetMean, sourceMean);
    }
    // P10 is the discharge point. The support height and drive end are CAD
    // dimensions; registration only shifts the belt+feeder across its width.
    const drop = points.P10;
    belt.centerZ = drop && drop.length >= 3 && drop.every(Number.isFinite)
      ? robotPointToWorld(drop).z : 0.150;
    beltFrame.position.z = belt.centerZ - 0.150;
    registerBow(points.P15);
    scene.updateMatrixWorld(true);
  }

  return { setJoints, alignTray, placeBow, wrist, nozzleTip, pieces, belt };
}
