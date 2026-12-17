# Body figure models (`body-male.<hash>.glb`, `body-female.<hash>.glb`)

HealthOS shows one of two morphable, rigged figures, bundled locally: `body-male.c32cbaac.glb` and
`body-female.ad0140c7.glb`. The viewer fetches only the one it shows; no remote runtime request is
made. Both are generic people made for HealthOS. They depict no real person, and they contain
nothing from MakeHuman or from the earlier figure.

The two models and their textures are covered by the project's MIT licence; see [LICENSE.md](LICENSE.md).

## How they were made (November 20, 2026)

1. **Reference images.** For each figure, front, side and back reference images were generated with
   GPT Image 2.6 through Higgsfield from text prompts describing a generic adult in fitted dark
   training clothes, standing in a relaxed A-pose under even studio light. The prompts name no
   person and no reference photograph was used.
   - male: average healthy build, moderate muscle tone, about 20 % body fat;
   - female: slim-average healthy build, light muscle tone, about 22 % body fat.
2. **Mesh and textures.** The mesh and its textures were generated from those images with
   Higgsfield's "Multi-Image to 3D" (Meshy).
3. **Body variants.** For each figure, four variants (overweight, lean, muscular, low-muscle) were
   generated the same way (reference images from text prompts, then Multi-Image to 3D). The
   prompts name a body-fat percentage and weight at the same height:

   | target | male | female |
   | --- | --- | --- |
   | `fat_high` | about 35 % fat, 105 kg | about 40 % fat, 92 kg |
   | `fat_low` | about 8 % fat, 58 kg | about 14 % fat, 50 kg |
   | `muscle_high` | muscular, about 15 % fat, 88 kg | muscular, about 20 % fat, 70 kg |
   | `muscle_low` | untrained, about 20 % fat, 60 kg | untrained, about 26 % fat, 52 kg |

   These numbers describe what was asked for. The weights the viewer uses are measured instead
   (step 5); the fat percentages are still these nominal prompt values.
4. **Base mesh and morph targets.** With original Blender scripts (kept outside the repository), the
   basis mesh was welded, reduced to its largest connected part, decimated to 40,000 triangles and
   scaled to 1.75 m with the feet at y = 0. Each variant's shape was transferred onto the basis mesh
   as a morph target, so all five shapes share one topology and one texture set.
5. **Corrections (November 21, 2026).** The enclosed volume of every shape was measured at 1.75 m.
   It showed that some generated variants barely changed weight (the male low-muscle variant had
   almost the basis volume). With original scripts, without generating anything new, the targets
   were corrected by combining the existing displacement fields:
   - `fat_low` and `muscle_low` of both figures were made thinner, partly by subtracting a share
     of the opposite target (`fat_high` from limbs and chest, `muscle_high`), so each reads apart
     from the basis;
   - the belly of both `fat_high` targets was smoothed on the surface (a masked Taubin filter
     along the normal), which removes grooves and creases but keeps the large shape;
   - small clusters of flipped triangles were moved back; none are left on the man, a few remain
     at the lower edge of the woman's sports bra;
   - `muscle_high` was left as generated.

   The base colour and normal maps were corrected in the same UV layout: the shorts and bra edges
   and the waistband were repainted as one clean line (the generator had painted frayed brush
   strokes across them and the atlas padding bled light dots into them), and the normal map was
   flattened along those edges.

   Measured volumes, taken by the viewer as weights at about 1 kg per litre:

   | shape | male (L) | female (L) |
   | --- | ---: | ---: |
   | basis | 69.8 | 57.9 |
   | `fat_high` | 104.2 | 91.4 |
   | `fat_low` | 55.7 | 48.6 |
   | `muscle_high` | 86.8 | 74.9 |
   | `muscle_low` | 59.8 | 48.1 |

   `src/body-metrics.js` maps a profile onto these and is approximate. It bounds two shapes that are
   not believable at full strength: `fat_low` and `muscle_low` together (47.3 L male, 39.5 L female)
   are held so the sum of their weights stays at 1.25 for the man and 1.05 for the woman, which
   measures about as thin as the thinnest single target; and the woman's `muscle_high`, which is
   bodybuilder-like at full strength, stops at 0.6.
6. **Web packaging.** A small Node script on `@gltf-transform/core` 4.5.1 and sharp 0.35.5 (also
   outside the repository):
   - removed the emissive texture and set the emissive factor to 0;
   - base colour: the corrected 2048² PNG → 1024² lossy WebP (quality 90);
   - normal map: the corrected 2048² PNG → 512², rounded to 7 bits per channel, **lossless** WebP. Lossy WebP's
     4:2:0 chroma subsampling bends normals, so it is not used for normal maps;
   - metallic-roughness: 2048² JPEG → 1024² lossy WebP (quality 85); G is roughness, B (metallic)
     is close to 0, R is unused;
   - wrote `extras.healthos` on the scene (below);
   - then `npx @gltf-transform/cli@4.5.1 meshopt in.glb out.glb --quantize-texcoord 14`
     (`EXT_meshopt_compression`, `KHR_mesh_quantization`, `EXT_texture_webp`). The browser decodes
     with three's bundled `three/addons/libs/meshopt_decoder.module.js` (WebAssembly, needs
     `'wasm-unsafe-eval'` in the CSP).

   The texture sizes were chosen by rendering the real overview panel at 1440×900, 1920×1080 and
   2560×1440 (device pixel ratio 2; the viewer caps it at 1.75) with the 2048² textures, with 1024²
   textures and with this set. Across those the figure-only crops differed by a mean of at most
   0.22 of 255 per channel, and no difference was visible side by side; the larger textures were
   bytes nobody sees at panel size. Larger textures would matter only for a close-up view, which
   the interface does not have.

## Skeleton and poses (November 28, 2026)

Both figures were rigged with original Blender 5.2 scripts (kept outside the repository; no downloaded
rig, no auto-rigging service). Joint positions were measured from each mesh automatically (horizontal
cross-sections for crotch, armpits and neck; the arm axis fitted through cross-section centres; the wrist
as the thinnest cross-section; elbow, knee and hip from body proportions), giving a 31-joint skeleton:
spine chain, clavicles, upper arm, forearm with a twist joint, hand, one joint pair for the four fingers,
a two-joint thumb, thigh, shin, foot and toes. Skin weights came from Blender's automatic (heat) weights
on a copy of the mesh with UV seams welded; the feet, hands and forearm twist were then re-weighted by
script along each bone axis, because the heat weights there were wrong. No weight was painted by hand.
The five poses were set by script as joint rotations: `pose_relaxed` (default), `pose_flex`, `pose_side`,
`pose_run` and `pose_walk`, each a one-key glTF animation, plus a companion `pose_*__fat_high` for each that
opens the arms a little so they do not sink into the `fat_high` body; the viewer blends the two by the
`fat_high` weight. The mesh, its triangle order, UVs, morph targets and textures are unchanged (textures are
byte-identical); the bind pose is still the authored A-pose, and the joint nodes default to
`pose_relaxed`. Every pose puts the lowest point of the basis shape at y = 0 and the surface centroid on
the turn axis; ground contact per pose and shape is written to `extras.healthos.poses.ground`. The files
were checked with the Khronos glTF-Validator (no errors or warnings), loaded in three.js and re-imported in
Blender. Known limits: with the arms down, the inner upper arm passes into the chest inside the armpit fold
(hidden, up to about 4 cm deep), and in `pose_run` the groin crease folds into itself under the shorts.

What was automatic and what was chosen by hand: the joint positions, the skeleton, the heat weights and
their foot, hand and twist corrections, grounding and centring, the overlap counts, packaging, validation
and the review renders were done by script. The pose angles and directions, the `fat_high` companion
angles, the joint proportions (elbow at 56 % from shoulder to wrist, knee at 28.5 % of the height, hip
10 cm above the crotch) and the widths of the weight transitions are numbers chosen by hand and written
into the scripts; they were tuned over a few rounds by looking at renders. No weight was painted with a
brush and the mesh was not edited. The packaging kept the original settings (positions 14, normals 8,
UVs 14 and weights 8 bits) and the original vertex and triangle order. The tools were Blender 5.2
(GPL, used only as a tool), `@gltf-transform/core` 4.5.1 and meshoptimizer 1.3.0 (MIT), the Khronos
glTF-Validator (Apache-2.0) and three.js 0.186.1 (MIT); no paid generation service was used for this step.

## Contents

Both files share this layout:

- **Mesh:** one skinned mesh `Body` (skin `BodySkin`, 31 joints under the empty root `Skeleton`)
  with a single material. glTF Y-up, feet at y = 0, 1.75 m tall at the basis, facing +Z. 40,000
  triangles. POSITION, NORMAL, TANGENT, TEXCOORD_0, JOINTS_0 and WEIGHTS_0 (at most four joints per
  vertex). Joint names use `_L`/`_R` (`upper_arm_L`); `_L` is the figure's left, +X.
- **Pose:** bind pose A-pose; joint nodes default to `pose_relaxed`; five named one-key animations,
  each with a `__fat_high` companion (ten in all).
- **Morph targets:** `fat_high`, `fat_low`, `muscle_high`, `muscle_low`, with POSITION and NORMAL
  deltas, default weights 0.
- **Material:** PBR with `baseColorTexture` (photographic skin, hair and painted clothing: shorts
  for the man, sports bra and shorts for the woman), `normalTexture` and
  `metallicRoughnessTexture`; double-sided as generated. The skin tone is in the texture, so no
  tint is applied.
- **Extras:** `extras.healthos` on the scene carries `figure` (`male` or `female`), `poses` (the
  default, the list, the `fat_high` companions and the ground contact per pose and shape) and
  `suggestedNormalScale` with `max` 1, `min` 1, `exponent` 1 and `fatLowGain` 0, so the normal-map
  strength stays 1 for every shape. These normal maps hold face, hand and fabric detail baked from
  the generated mesh, not a separate muscle relief, so fading them under fat (as the earlier figure
  did) would flatten the face and hands without hiding anything.

| file | bytes | base colour | normal | metallic-roughness |
| --- | ---: | ---: | ---: | ---: |
| `body-male.c32cbaac.glb` | 1,069,912 | 72,878 | 131,516 | 19,566 |
| `body-female.ad0140c7.glb` | 1,286,256 | 131,290 | 231,204 | 39,282 |

The file name carries the first 8 hex digits of the file's SHA-256, so `/models` can be served
with an immutable cache header; a changed model needs a new name and an update of `MODEL_URLS` in
`src/body.js`.

## Known defects

Left for a later pass: muscle shading painted into the base colour still shows faintly on the
overweight belly; a grey patch on top of the man's hair; a seam notch at the man's shoulder; a dark
strip under the fold of the man's shorts and a thin light band along the woman's neckline, both
seen only up close; a few flipped triangles at the lower edge of the woman's sports bra in
`fat_high` and `muscle_low`; hands and feet do not change with body shape.

The viewer does not let the figure receive shadows (`src/body-model.js`): the key light's shadow
of the torso on the arm and of one leg on the other was hard-edged at several turn angles. The
figure still casts its floor shadow.

## Historical note

The earlier `body.d736859b.glb`, a single male figure built from MakeHuman CC0 assets, and its
bundled CC0 licence text were removed from the repository on November 20, 2026. They remain in the
Git history.
